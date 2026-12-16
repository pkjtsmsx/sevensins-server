#!/usr/bin/env python3
"""TitanStack game server (login handshake).

Wire format, recovered from libil2cpp.so (see docs/GAME_SERVER.md):

  frame = RC4_stream( [chksum][type][size:u32 big-endian] + protobuf_body )

  * ONE RC4 keystream per direction, per connection, covering header+body of
    every frame -- not re-keyed per message.
  * header is 6 bytes: TitanStack.Header cctor sets ChkSumLen=1, MsgTypeLen=1,
    MsgSizeLen=4, so HeaderLen=6.
  * chksum = ChkSumKey ^ ((MsgTypeMul * type + size) % ChkSumMod)
           = 0x5C ^ ((3 * type + size) % 30)

Body is a protobuf-net `titan.Client`:
  1 = cmd (uint)   11 = login   12 = login_reply   13 = queue_reply   31 = rpc_pack
  Login       : 1 = username (string), 2 = password (bytes), 3 = json_data (string)
  LoginReply  : 1 = success (bool),    2 = errno (uint)
"""
import socket, threading, time, os, sys, json
import player_state as ps
import battle as bt
try:
    import battle_inspector as binspect
except ImportError:                                                    # noqa: BLE001
    # DEV-ONLY TOOL, deliberately not shipped to the phone: it can rewrite live battle
    # traffic, and it is for this machine only. The import has to be optional rather
    # than assumed, or a hot update lands a server that dies at import on the device --
    # the module simply is not in the zip. The stub keeps every call site below
    # unchanged and leaves the battle path exactly as it is when disarmed.
    class _NoInspector:
        @staticmethod
        def armed():
            return False

        @staticmethod
        def intercept(*_a, **_kw):
            return False

        @staticmethod
        def set_rebuilder(_fn):
            pass

        @staticmethod
        def serve_background(*_a, **_kw):
            raise OSError("battle_inspector is not installed")

    binspect = _NoInspector()
# The pure transport layer -- RC4, framing, protobuf and RPC packing -- lives in
# wire.py. `import *` is scoped by wire's __all__, so this pulls exactly the named
# primitives (make_rpc, rpc_pack, pb_field_bytes, RC4, ...) and nothing else, which
# is why every call site below stays unchanged.
# Explicit, not `import *`. The star form disabled pyflakes' undefined-name check for
# this ENTIRE module ("unable to detect undefined names"), which is how ten references
# to a bare `cx` in lifted handlers got past every static check and would have been a
# NameError on the first fight started -- see the registry migration commits. With the
# list spelled out, an undefined name is a lint error again, across all 3,900 lines.
from wire import (RC4, KEY_C2S, KEY_S2C, HDR_LEN, MSG_LOGIN, MSG_RPC, chksum,
                  login_reply, make_header, make_rpc, parse_rpc, pb_parse, rpc_pack)

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 22110
LOG = os.path.join(os.path.dirname(__file__), "titan_server.log")


# Whether every frame's body is written to the log as hex. Off by default: it is the
# single biggest thing in the file (a 49 MB titan_server.log was almost entirely hex),
# and the decoded `RPC index=.. cmd=.. int=.. str=..` line that always follows carries
# what a reader wants day to day. Turn it on when reverse-engineering a new command --
# the raw bytes are exactly what that work needs and nothing else records them.
LOG_BODIES = os.environ.get("SEVENSINS_LOG_BODIES", "") not in ("", "0", "false", "no")

# Rotation. `main.py` on the phone rotates crash.log at 256K and says "a phone should
# not grow a log"; this file grows far faster and had no cap at all. One generation is
# kept (`.1`), which is enough to read what led up to a restart.
LOG_MAX_BYTES = 4 * 1024 * 1024
_log_lock = threading.Lock()


def _rotate_log_locked():
    try:
        if os.path.getsize(LOG) <= LOG_MAX_BYTES:
            return
    except OSError:
        return
    try:
        os.replace(LOG, LOG + ".1")
    except OSError:
        pass                    # a log that cannot rotate must never take the server down


def log(s):
    line = time.strftime("%H:%M:%S ") + s
    print(line, flush=True)
    # One lock across every connection thread: a per-line `open(..., "a")` from N
    # threads is fine for short lines, but a rotate racing a write loses lines.
    with _log_lock:
        _rotate_log_locked()
        with open(LOG, "a") as f:
            f.write(line + "\n")


def log_frame(direction, mtype, body):
    """The `[<]`/`[>]` line for one frame. Hex only when LOG_BODIES is on."""
    if LOG_BODIES:
        log(f"[{direction}] type={mtype} size={len(body)} body={body.hex()}")
    else:
        log(f"[{direction}] type={mtype} size={len(body)}")


# ---- session RPC (application layer; the primitives it uses are from wire) -----
# ClientRpc.lookup dispatches on Rpc.index, a per-subsystem constant (full list in
# re/rpc_client_cmds.txt).
PLAYER_SESSION = 0x90AD873D          # server -> client
PLAYER_SESSION_SERVER = 0x910208AB   # client -> server

# Stable for the process lifetime: HandleHeartbeatReply latches boot_time and
# reset_day_time on the first reply, then pops a "server rebooted" (msg 31) or
# "daily reset" (msg 30) confirm dialog on any later heartbeat whose values differ.
BOOT_TIME = int(time.time())
RESET_DAY_TIME = BOOT_TIME - (BOOT_TIME % 86400)

# Game.Player.Session.PlayerSession.OnClientCmdReceived switch:
SESSION_NOTIFY_LOGGED_IN = 1
SESSION_NOTIFY_LOGGED_OUT = 2
SESSION_HEARTBEAT_REQUEST = 16   # client -> server
SESSION_HEARTBEAT_REPLY = 17     # server -> client


def notify_logged_in():
    """PlayerSessionClientCmd cmd=1. HandleNotifyLoggedIn takes no args; it just
    needs IsConnected+IsLoggedIn+IsDone on the establish request, then dispatches
    SessionLoggedInEvent and starts the heartbeat coroutine."""
    # PlayerSessionClientCmdRT.build reads uint32[0][0]=cmd, uint64[0][0]=id,
    # uint32[1]=intargs, string[0]=strargs -- all four slots must be present.
    return rpc_pack(make_rpc(PLAYER_SESSION,
                             uint32s=[[SESSION_NOTIFY_LOGGED_IN], []],
                             uint64s=[[0]],
                             strings=[[]]))


# --- subsystem sync -------------------------------------------------------
# SyncUtil.GetSyncCmds calls each subsystem's SendSyncCmd, which fires a ServerCmd
# and then WaitRpcEvents({event}) -- the async op completes only when a ClientCmd
# with that event id arrives. SyncWithServer blocks on all of them, logging
# "Subsystem '<name>' still in syncing..." every 5s until each op is done.
#
# IMPORTANT: WaitRpcEvents does NOT wait on a command id. Each Player* manager has
# TWO dispatchers -- `CmdEvent` (EventDispatcher<JsCmdEventArgs>, keyed by rpc cmd,
# what OnClientCmdReceived raises) and `Event` (EventDispatcher<XEvent>, keyed by an
# XEventType constant). SendSyncCmd's WaitRpcEvents binds to `Event`, so its int[]
# holds XEventType values, e.g. BackpackEventType.SYNCED = 4 (and the interrupt id
# 255 = RPC_ERROR). Do not confuse those 4s: sending backpack *cmd* 4 lands in
# HandleSellReply and throws.
#
# Backpack sync: HandleSyncSubBackpackRply appends strargs[0] to a per-cbpType
# StringBuilder and, when intargs[0]==1 (final chunk), JSON-deserializes it into
# deBackpackDatas[cbpType]. IsSyncReady requires keys 1,2,3,4 to be present before
# SyncdBackpackDatas will raise SYNCED. cmds 84..87 map to cbpType 1..4.
# BackpackItemsData.backpackItemData is [JsonProperty("sid")] with a custom
# [JsonConverter(LuaTableConverter)] -- so the wire key is "sid", NOT the field name.
# LuaTableConverter.ReadJson always returns a dictionary built by the contract
# resolver, so the field is only ever null when "sid" is absent altogether; that
# null is what SyncdBackpackDatas dereferences (`value.backpackItemData` at +0x10).
EMPTY_BACKPACK_JSON = '{"sid":{}}'

# Energy keys from the [JsonProperty] thunks: type/energy/energy_cap/
# refresh_time_bias. Energy.GetEnergy() just returns the stored _energy, and the dict
# is keyed by the EnergyType enum value (Action=1 is stamina; 16/17/18 are the arena
# pools). An empty dict leaves the player at 0 stamina and campaign refuses to start.
ENERGY_JSON = ('{"energies":{'
               '"1":{"type":1,"energy":999,"energy_cap":999,"refresh_time_bias":0},'
               '"16":{"type":16,"energy":99,"energy_cap":99,"refresh_time_bias":0},'
               '"17":{"type":17,"energy":99,"energy_cap":99,"refresh_time_bias":0},'
               '"18":{"type":18,"energy":99,"energy_cap":99,"refresh_time_bias":0}}}')

# Dictionary<CurrencyType,uint>: Cash=1, Mira=16, RealCash=32, DMMCash=48,
# GuildPoints=64.
CURRENCY_JSON = '{"1":999999,"16":99999,"32":9999,"48":0,"64":0}'

# Level JSON keys come from the [JsonProperty] thunks: type/uid/lv/xp/xp_cap/
# lv_min/lv_max, with LevelType.Player = 1.
PLAYER_LEVEL_JSON = ('{"levels":{"player_level":{"type":1,"uid":"player_level",'
                     '"lv":1,"xp":0,"xp_cap":100,"lv_min":1,"lv_max":200}}}')

# PlayerCharData deserializes from a single JSON OBJECT (not an array). Its wire keys
# come from [JsonProperty] and again differ from the field names: charDic->"pro_chars",
# charGroupRecord->"group_tbl", charIDDic->"id_tbl". The three dictionaries use
# LuaTableConverter, so omitting a key leaves that dictionary null.
# Newtonsoft also builds it through the parameterized ctor
# PlayerCharData(List orgArenaTeam, List sort_list, List act_collection), which
# iterates all three without null checks -- omit any and the ctor itself NPEs.
EMPTY_CHAR_JSON = ('{"pro_chars":{},"group_tbl":{},"id_tbl":{},"formations":[],'
                   # showgirl is fed straight into DesignCharForm.GetRow with no
                   # zero-check (receivedShowgirlData), so it must be a real row id;
                   # DesignCharForm has 3633 rows starting at 1.
                   '"add_char":0,"showgirl":1,"state":0,"offset":"","helper":"",'
                   '"book_rank":0,"book_xp":0,'
                   # acPeriod = actCollectionPeriod (List<uint>); the ctor does NOT
                   # initialise it, so omitting the key leaves it null and
                   # UIMainMenuBtn.onRefresh_ActCollection NPEs during
                   # PanelMain.OnEnterMainPage, aborting the whole main-page setup.
                   '"acPeriod":[],'
                   '"orgArenaTeam":[],"sort_list":[],"act_collection":[]}')

# (server_index, server_cmd) -> (name, [(client_index, cmd, intargs, strargs), ...])


def uint64_msg(index, cmd, intargs=(), strargs=(), req_id=0):
    """Build shape A: uint32[0][0]=cmd, uint64[0][0]=id, uint32[1]=intargs,
    string[0]=strargs. Used by Backpack, Stage, Mail.

    Some stage requests carry a meaningful id (RequestServerAvgSync puts the AVG id
    there), so echo it back rather than always sending 0."""
    return rpc_pack(make_rpc(index,
                             uint32s=[[cmd], list(intargs)],
                             uint64s=[[req_id]],
                             strings=[list(strargs)]))


# **Every backpack push has to re-stash the cmd-83 info rows, or the client rolls the
# item COUNTS back to the login snapshot.**
#   - cmd 83 `HandleBackpackInfosRply` (0x18E9B2C) does not apply anything: it only
#     stores strargs[0] in `syncBpInfosJson`.
#   - a storage sync 84-87 with dataEnd=1 ends in `HandleSyncSubBackpackRply`
#     (0x18E9C18) -> `SyncdBackpackDatas` (0x18EDEA0), which calls
#     `SetBackpackInfo(syncBpInfosJson)` -- i.e. it REPLAYS whatever the last 83 said.
#   - cmd 145 carries its own info rows and applies them, but does NOT touch
#     `syncBpInfosJson`.
# So a 145 that raised the Soulmirror counter to 52 was silently undone by the very
# next cmd-84 push replaying the login-era "42", which is why the count looked frozen
# until some later action happened to be the last thing on the wire. Prefixing an 83
# to every one of these keeps the stash in step.
#
# It has to be its OWN message: packing the 83 and the 84 as two RPCs in one
# `rpc_pack` list hung the client at 31% of the loading bar -- it acts on the first
# RPC of a message and drops the rest, so the storage syncs never arrived. `send`
# therefore emits the refresh as a separate frame, keyed off the tag below.
BP_INFO_REFRESH_CMDS = (84, 85, 86, 87, 145)
_bp_ctx = threading.local()      # .state -- whose info rows ride along with a push


class _BpMsg(bytes):
    """A backpack push that remembers its cmd, so `send` can precede it with an 83."""
    cmd = None


def backpack_msg(cmd, intargs=(), strargs=()):
    msg = _BpMsg(uint64_msg(0xC4A53FC0, cmd, intargs, strargs))
    msg.cmd = cmd
    return msg


def backpack_info_msg(state):
    """The bare cmd-83 refresh -- built directly so it carries no tag of its own."""
    return uint64_msg(0xC4A53FC0, 83, [], [ps.backpack_info_json(state)])


def twostr_msg(index, cmd, g0=(), g1=()):
    """Build shape D (PlayerFriend): uint32[0][0]=cmd, string[0], string[1] --
    two separate string wrapper groups, no int args at all."""
    return rpc_pack(make_rpc(index, uint32s=[[cmd]], strings=[list(g0), list(g1)]))


def jsagent_msg(cmd, module, intargs=(), strargs=()):
    """PlayerJSAgent's own shape -- it is the only subsystem that carries a JS module
    name alongside the args. PlayerJSAgentClientCmdRT.build pops, in order,
    string[0]=moduleName, uint32[0][0]=cmd, uint32[1]=intargs, string[1]=strargs,
    and it pops all four UNCONDITIONALLY, so every group must be present even when
    empty (twostr_msg omits the int-args group and would break the pop sequence)."""
    return rpc_pack(make_rpc(PLAYER_JSAGENT,
                             uint32s=[[cmd], list(intargs)],
                             strings=[[module], list(strargs)]))


def uint_msg(index, cmd, intargs=(), strargs=()):
    """Build shape: uint32[0][0]=cmd, uint32[1]=intargs, string[0]=strargs (no uint64).
    Used by Char, Energy, General, Level, OFA, Gacha, Shop."""
    return rpc_pack(make_rpc(index,
                             uint32s=[[cmd], list(intargs)],
                             strings=[list(strargs)]))


def sint_msg(index, cmd, intargs=(), strargs=()):
    """The other common build shape (PlayerBattle, PlayerCurrency, ...):
    uint32[0][0]=cmd, sint32[0]=intargs, string[0]=strargs -- no uint64 slot, and
    the args are SIGNED (zigzag). Always confirm a subsystem's
    Player<X>ClientCmdRT$$build before reusing this; the layouts are not uniform."""
    return rpc_pack(make_rpc(index,
                             uint32s=[[cmd]],
                             sint32s=[list(intargs)],
                             strings=[list(strargs)]))


# (server_index, server_cmd) -> (name, [encoded rpc bodies to send in order])
# --- gameplay RPC handlers (client request -> our reply) ---------------------
# Distinct from the sync table: these answer in-game actions rather than the one-shot
# login sync. Reply cmd ids come from the Player<X>Rpc{Request,Reply}Cmd enums.
PLAYER_STAGE = 0xFB3F665A          # server -> client
PLAYER_STAGE_SERVER = 0xFA90E9CC   # client -> server
STAGE_REQ_EXECUTE, STAGE_REQ_NEWBIE = 2, 257
# AUTO PLAY (the offline sweep). PanelAutoPlay.OnButtonStartClick (0x175CBD4) branches on
# its mode: Offline COMMON/EXPRESS both call RequestServerStageAutoStart -> **cmd 3**
# with [stageID, count, useQuickBattleCoupon]; Online instead loops real battles through
# cmd 2. The client polls its state with cmd 6 and can stop with cmd 7.
STAGE_REQ_AUTO_START, STAGE_REQ_AUTO_SYNC, STAGE_REQ_AUTO_STOP = 3, 6, 7
# HandleAutoSync (0x180A2DC) takes a whole StageSyncData and reads its `auto` dict.
STAGE_RPLY_AUTO_SYNC = 24
# HandleAutoSuccess (0x180ABA8) needs intargs of EXACTLY length 2 -- [stageID, count] --
# and returns silently on any other length. Its confirm 401 reads "Autoplay COMPLETED.
# Stage {0} / Time(s) {1}", so it belongs at the END of a sweep, not the start. Sending
# it on Start told the player their 99 runs had already finished the instant they
# pressed the button. HandleAutoStop (0x180ADAC) is EXACTLY 3 intargs and its confirm
# 402 is "Autoplay STOPPED. Stage {0} / Times {1} / Elapsed Time {2} sec" -- so the
# third argument is elapsed SECONDS, and it belongs on an early cancel.
STAGE_RPLY_AUTO_SUCCESS, STAGE_RPLY_AUTO_STOP = 33, 34
STAGE_RPLY_EXECUTE = 18            # -> StageEventType.EXECUTE_SUCCESS (2)
# AVG (story cutscene) sync. The client calls RequestServerAvgSync(avgID, replayMode)
# when a scene with choices starts -- avgID rides in the uint64 id slot -- and leaves
# the option buttons LOCKED until the reply lands.
STAGE_REQ_AVG_SYNC, STAGE_RPLY_AVG_SYNC = 4, 20
STAGE_REQ_AVG_CHOICE, STAGE_RPLY_AVG_CHOICE = 5, 21
STAGE_RPLY_END_REWARD = 23         # -> PlayerStage.HandleEndReward
# HandleSyncReplyCmd: intargs [chunk, total, _, SP_Points], strargs[0] = StageSyncData.
STAGE_REQ_SYNC, STAGE_RPLY_SYNC = 1, 17
# "Drop Info" on a stage. HandleGetDropsReplyCmd (RVA 0x180A9DC) reads intargs[0] as the
# stage id and deserializes strargs[0] as List<uint> item ids, then raises StageEvent 4.
# Unanswered, the button does nothing at all.
STAGE_REQ_GET_DROPS, STAGE_RPLY_GET_DROPS = 8, 25
# PlayerShop. 259 -> 515 is the login sync; 260 -> 516 is SendSyncShopGoodsCmd, sent when
# a store TAB is opened, carrying [shopID, syncBaughtData].
SHOP_SERVER, SHOP_CLIENT = 0x94357119, 0x959AFE8F
SHOP_REQ_BUY, SHOP_RPLY_BUY = 258, 513
SHOP_REQ_SYNC, SHOP_RPLY_SYNC = 259, 515
SHOP_REQ_SYNC_GOODS, SHOP_RPLY_SYNC_GOODS = 260, 516
# Drop Info for a SELECTOR (`_action 7`). PanelItemInfo.OnPanelDirty (0x15AA038) sends
# the box-list request to the BACKPACK for `_action 2` but to the SHOP for `_action 7`:
# PlayerShop.RequesQueryCouponList (0x18058E8) is ShopRpcServerCmd 0x111, intargs
# [itemID]. The reply is HandleQueryCouponRply (0x1804D98, jumptable case 0x211), which
# reads strargs[0] as List<List<uint>> exactly like the box list and calls
# ShowCouponItemInfoPopup -- the variant that turns ON the footer label (text 108806,
# "Select and acquire 1 Item or Cast.").
SHOP_REQ_QUERY_COUPON, SHOP_RPLY_QUERY_COUPON = 273, 529
# The "GO!" button on a quest step that sends you shopping. PlayerShop.
# SendGoodsIDToShopIDCmd (0x180597C) is ShopRpcServerCmd 0x105 = 261 with intargs
# [goodsID] -- the goods id comes straight off the quest row's `_case_v1`. The reply
# is HandleSendGoodsIDToShopID (jumptable case 0x205 = 517), which logs
# "shopID={0}, tabID={1}", requires intargs._size >= 2, and calls
# PanelStore.EnterSpecificStore(filterID=intargs[1], shopID=intargs[0]). Unanswered,
# the button simply does nothing -- no error, no overlay, no navigation.
SHOP_REQ_GOODS_TO_SHOP, SHOP_RPLY_GOODS_TO_SHOP = 261, 517
# PlayerOFA. 1 -> 257 static banners, 2 -> 258 event banners, 3 -> 259 banner CONTENT.
OFA_SERVER, OFA_CLIENT = 0xAE866295, 0xAF29ED03
OFA_REQ_CONTENT, OFA_RPLY_CONTENT = 3, 259
# Digit-encoded unlock mask for AVG choices -- digit i names the option to unlock at
# button i, so 4321 opens options 1..4 (the panels never have more than a handful).
#
# TODO (higher difficulties): the real rule is that an option you have already taken is
# LOCKED OUT when you meet the scene again on a higher difficulty -- a three-option scene
# offers two the second time, one the third. That is exactly what this mask is for, so it
# becomes "the digits of the options not yet used" instead of a constant, and the picks
# have to be stored per (scene, difficulty) rather than per scene. Deferred until there
# is a second difficulty to test against; see docs/GAME_SERVER.md §6.
AVG_OPTIONS_UNLOCKED = 4321
# PlayerLoginBonus. Note the reply is 17, not servercmd+0x100 -- see SYNC_REPLIES.
# PlayerMail. Requests are ODD, replies EVEN: 3 -> 2 (the login-time list), 5/7 -> 8
# (receive), 9 -> 10 (delete). Opening the Mail PANEL sends cmd **1**, not 3, and unlike
# the login sync it carries a real request id which the reply MUST echo -- the panel
# waits on an AsyncOp keyed by that id, so an unmatched reply is silently dropped and it
# sits on "Data Loading..." forever (SetMailList ends in PanelLoadingWaiting.Close()).
PLAYER_MAIL = 0x93F5C551               # server -> client
PLAYER_MAIL_SERVER = 0x925A4AC7        # client -> server
MAIL_REQ_LIST_PANEL, MAIL_REQ_LIST_SYNC = 1, 3
MAIL_REQ_RECEIVE, MAIL_REQ_RECEIVE_ALL = 5, 7
MAIL_RPLY_LIST, MAIL_RPLY_UNREAD, MAIL_RPLY_RECEIVE = 2, 4, 8

PLAYER_LOGINBONUS = 0xFFB98ABA         # server -> client
PLAYER_LOGINBONUS_SERVER = 0xFE16052C  # client -> server
LOGINBONUS_REQ_SYNC, LOGINBONUS_RPLY_SYNC = 1, 17
# The client NEVER asks for the return-login bonus -- `RequestServerSync` sets
# `WaitReturnLoginDataSync` when it sends cmd 1, and `DoSyncLoginReturnBonusData` then
# waits on that flag (running WaitingForReturnLoginDataSync) instead of proceeding to
# SetCurUIDirty. Only the server can clear it, and the single place that does is inside
# **HandleDailyBonusCmd** -- which needs intargs with **at least 3 entries**, computes
# `intargs[2] + now`, stores it, and then zeroes the flag. Its dispatcher case is in the
# 17..20 jump table; 17 is the sync and 19 is the periodic card, so this is 18 or 20.
# cmd 33 was tried first (its body is just `SyncTimer = 0`) and did NOT stop the timeout.
LOGINBONUS_RPLY_RETURN_SYNC = 33
LOGINBONUS_RPLY_DAILY = 18

NEWBIE_STAGE_ID = 1101             # campaign 1-1, the tutorial fight
# Clearing the tutorial also hands the player Jacqueline, silently -- she is not on the
# results panel, she is simply in the roster afterwards. 11001 is her playable row
# (_alignment 104 = the 4* Awaker band, and _growStar[3] = 11004 is a real rung, so
# star 4 is a tier she actually has).
TUTORIAL_GIFT_CHAR = 11001
TUTORIAL_GIFT_STAR = 4
TUTORIAL_GIFT_LV = 1

PLAYER_QUEST = 0x12821D92          # server -> client
PLAYER_QUEST_SERVER = 0x132D9204   # client -> server
# PlayerQuest.OnClientCmdReceived handles only 529 (the chunked sync, intargs
# [chunk, total]) and 513 (completion reward popups, intargs in [questID, itemID,
# count] triples). Build shape C -- pop_uint32(0)=cmd, pop_uint32_array(1)=intargs,
# pop_string_array(0)=strargs, checked in PlayerQuestClientCmdRT$$build.
QUEST_REQ_SYNC, QUEST_RPLY_SYNC = 272, 529
# RequestServerQuestCompleted -> PlayerQuestServerCmd(0x101) with the claimed quest
# ids as the uint list. This is the "Collect Reward" tap: clearing a stage only makes
# a quest CLAIMABLE, and the newbie tutorial does not advance past the 1-1 goal until
# this round trip completes it. Reply 513 pops the reward (intargs in
# [questID, itemID, count] triples) and 529 records the completion.
QUEST_REQ_COMPLETED, QUEST_RPLY_REWARD = 257, 513


def quest_sync_msg(st):
    return uint_msg(PLAYER_QUEST, QUEST_RPLY_SYNC, [1, 1], [ps.quest_json(st)])


def autorun_payout(state, stage_id, count):
    """Pay `count` clears of `stage_id` -> the sync messages to send.

    A sweep pays exactly what beating the stage by hand pays, N times, from
    bt.stage_drops_for -- the same call Battle.drops() wraps.
    """
    stage_id, count = int(stage_id), int(count)
    if count < 1:
        return []
    buckets, totals = set(), {}
    # A Temple clear offers TWO candidates and the player keeps ONE. A sweep cannot ask,
    # so it keeps the first -- taking both would pay double what playing by hand does.
    keep_one = bool(bt.starshard_temple_tier(stage_id))
    for _ in range(count):
        paid = bt.stage_drops_for(stage_id)
        for d in (paid[:1] if keep_one else paid):
            if isinstance(d, bt.RuneDrop):
                ps.grant_rune(state, d.item_id, d.slot, d.level, d.enhance)
                buckets.add("equipment")
                continue
            iid, n = d
            buckets.add(ps.grant_reward(state, iid, n))
            totals[iid] = totals.get(iid, 0) + n
    state["stages"].setdefault(str(stage_id), 15)
    log(f"    -> auto play paid {count}x stage {stage_id} -> "
        f"{totals or 'starshards'}")
    msgs = []
    if "char" in buckets:
        # A cast, a Bunrei or a skill book lands in the ROSTER now (grant_reward
        # routes `_action 1` there); the Cast List only refetches on login, so
        # without this push the reward popup plays and nothing appears.
        msgs.append(uint_msg(0x771EA36E, 528, [1, 1], [ps.char_json(state)]))
    if "backpack" in buckets:
        msgs.append(backpack_msg(84, [1],
                                 [ps.backpack_json(state, ps.BP_STORAGE_NORMAL)]))
    if "equipment" in buckets:
        # BACKPACK_CHANGE carries the item list AND the info rows, so the Starshards
        # panel's "Inventory n/999" follows the grant instead of going stale.
        msgs.append(backpack_msg(BACKPACK_CHANGE, [0],
                                 [ps.backpacks_all_json(state,
                                                        {ps.BP_STORAGE_EQUIPMENT}),
                                  ps.backpack_info_json(state)]))
    if "currency" in buckets:
        msgs.append(sint_msg(0xBC8FDA7C, 512, [], [ps.currency_json(state)]))
    if "energy" in buckets:
        msgs.append(uint_msg(0xAE487D79, 512, [], [ps.energy_json(state)]))
    return msgs


def autorun_settle(state, now):
    """Finish a sweep whose timer has run out -> the messages to send.

    The completion toast is cmd 33 (confirm 401, "Autoplay Completed"), which is why
    it must NOT be sent when the sweep starts.
    """
    job = ps.autorun_due(state, now)
    if not job:
        return []
    stage_id, count = int(job["stage_id"]), int(job["count"])
    ps.autorun_cancel(state)
    msgs = autorun_payout(state, stage_id, count)
    ps.save(state)
    # EXACTLY two intargs, or HandleAutoSuccess returns without a word.
    return [uint64_msg(PLAYER_STAGE, STAGE_RPLY_AUTO_SUCCESS,
                       [stage_id, count], [])] + msgs


def auto_sync_msg(st):
    """Push StageSyncData through **HandleAutoSync (cmd 24)**, not the general sync.

    Both carry the same payload, but only 24 dispatches StageEvent 1 -- the event the
    auto-play UI redraws on. Sending the state via cmd 17 alone left the client holding
    a perfectly good running sweep with nothing telling it to draw, so the panel closed
    and the sweep looked like it had finished instantly.
    """
    return uint64_msg(PLAYER_STAGE, STAGE_RPLY_AUTO_SYNC, [], [ps.stage_json(st)])


def stage_sync_msg(st):
    """Re-push StageSyncData. HandleSyncReplyCmd assigns tempJsonStr outright on
    chunk 1 and replaces PlayerStage.SyncData wholesale, so this is idempotent --
    and it also makes the client re-request the quest sync on its own."""
    return uint64_msg(PLAYER_STAGE, STAGE_RPLY_SYNC, [1, 1, 0, 0], [ps.stage_json(st)])


PLAYER_GACHA = 0x5B210AC7          # server -> client
PLAYER_GACHA_SERVER = 0x5A8E8551   # client -> server
# RequestServerDrawV2(index, sindex) -> server cmd 5. ReceiveDraw (client 258) wants
# intargs [ok, removeBox, a, b, c] (>=5; [0] must be 1 or it is treated as a failure,
# [1]==1 removes the box) and strargs [updatedBoxJson, resultsJson] where results is
# List<List<int>>; an optional strargs[2] is a newly-appearing box.
GACHA_REQ_DRAW, GACHA_RPLY_DRAW = 5, 258
# RequestDrawRoulette(boxId) -> server cmd 51 with intargs=[boxId] (0x18FD0FC).
# ReceiveDrawRouletteSuccess (307) wants intargs[0]=boxId, strargs[0]=results
# List<List<int>>, strargs[1]=the UPDATED RouletteInfo for that box; 308 is the failure.
GACHA_REQ_DRAW_ROULETTE = 51
GACHA_RPLY_ROULETTE_OK, GACHA_RPLY_ROULETTE_FAIL = 307, 308
# The redraw ("first gacha") pair. **cmd 20 = RedrawBoxDoGetDraw is the COMMIT** --
# "do get draw", i.e. actually take the roll; that is what the Collect! button sends
# (observed: Collect! -> cmd 20, Try Again -> a fresh DrawV2 cmd 5). Its reply 277
# takes intargs [boxId] and fires the pending callback when the box has no
# CashGachaGoodsID. RedrawSave (21 -> 278) is a separate save-to-history call:
# intargs [boxId], strargs[0] = List<List<int>> stored as box.History.
GACHA_REQ_REDRAW_GET, GACHA_RPLY_REDRAW_GET = 20, 277
GACHA_REQ_REDRAW_SAVE, GACHA_RPLY_REDRAW_SAVE = 21, 278
GACHA_DRAW_COUNT = 10


PLAYER_CHAR = 0x771EA36E           # server -> client
PLAYER_CHAR_SERVER = 0x76B12CF8    # client -> server

# The 15th subsystem, new in 2.2.7. It has no sync and no Data class -- it is a pure
# Puerts JS-RPC bridge, so anything routed through it is implemented in JavaScript
# rather than C#. Ultra Transcend (the super-limit upgrade) is the first user of it.
PLAYER_JSAGENT = 0x8FA20D6B        # server -> client (ClientRpc.lookup: -1885205141)
PLAYER_JSAGENT_SERVER = 0x8E0D82FD  # client -> server (ServerRpc _index: -1911717123)
JSAGENT_ULTRA_TRANSCEND = 290
# PlayerChar.RequestServerFormation(index, formationList, support) sends cmd 0x112
# with intargs [index + 1, support, 1] and the five slot uids as strargs; the reply
# is receivedFormation at cmd 530, which does formations[intargs[0] - 1] = <the
# FormationData in strargs[0]> and, when intargs[1] == 1, pops confirm message 19.
# CharRpcClientCmd.create -- "you have received these casts". Server-initiated: there
# is no matching request. `receivedCreateChar` (0x16992F0) deserialises strargs[0] as a
# **Dictionary<uid, CharData>**, AddChar's every entry into charDic, rebuilds the group
# record and dispatches CharEvent 4. It is both the real grant and the trigger for the
# single-pull reveal, and it is the only way a cast can arrive outside gacha -- the
# quest reward reply (513) builds an ItemPopupInfo whose CharDatas it never sets, so
# that path can only ever show an item card.
CHAR_RPLY_CREATE = 529
CHAR_REQ_FORMATION, CHAR_RPLY_FORMATION = 274, 530
# CharRpcServerCmd.sync_id_data / CharRpcClientCmd.sync_id_data -- the Soulpedia.
CHAR_REQ_SYNC_ID_DATA, CHAR_RPLY_SYNC_ID_DATA = 310, 567
CHAR_REQ_BOOK_RANK_UP, CHAR_RPLY_BOOK_RANK_UP = 311, 568
# CharRpcServerCmd.char_sell / CharRpcClientCmd.char_sell -- Unsummon.
CHAR_REQ_SELL, CHAR_RPLY_SELL = 291, 547
# CharRpcServerCmd.char_level_up / CharRpcClientCmd.char_level_up -- Level Training.
CHAR_REQ_LEVEL_UP, CHAR_RPLY_LEVEL_UP = 278, 534
# CharRpcServerCmd.char_rank_up / CharRpcClientCmd.char_rank_up -- Rank Up.
CHAR_REQ_RANK_UP, CHAR_RPLY_RANK_UP = 279, 535
# EX Rank Up: RequestSuperRankUp (0x16a0800) sends 289 with strargs=[uid]; the reply
# jumptable routes 545 into receivedOneCharAndRemove alongside 534..537, so the body
# is the same updated CharData as a regular rank up.
CHAR_REQ_SUPER_RANK_UP, CHAR_RPLY_SUPER_RANK_UP = 289, 545
# CharRpcServerCmd.char_plus_up / CharRpcClientCmd.char_plus_up -- Transcend.
CHAR_REQ_PLUS_UP, CHAR_RPLY_PLUS_UP = 280, 536
# Names and numbers below are from the CharRpcServerCmd / CharRpcClientCmd enums in
# the 2.2.7 dump, so they are authoritative rather than inferred.
CHAR_REQ_LIMIT_UP, CHAR_RPLY_LIMIT_UP = 281, 537          # Skill Up
CHAR_REQ_LIMIT_IMPART, CHAR_RPLY_LIMIT_IMPART = 288, 544  # Inherit
CHAR_REQ_KIZUNA_SET, CHAR_RPLY_KIZUNA_SET = 313, 569      # Soul Book Kizuna: equip
CHAR_REQ_KIZUNA_LVUP, CHAR_RPLY_KIZUNA_LVUP = 320, 576    # Soul Book Kizuna: level up
# CharRpcServerCmd.gift / CharRpcClientCmd.gift_reply -- Consonance karma gifts.
CHAR_REQ_GIFT, CHAR_RPLY_GIFT = 307, 564
# CharRpcClientCmd.update_friendly -- pushes {charId: [flv, fxp]} into charIDDic.
CHAR_RPLY_UPDATE_FRIENDLY = 552
# CharRpcClientCmd -> PlayerChar.getFlvRewards. intargs[0] = ONE char_flv row id, which
# it resolves in DesignCharFLvForm and appends to `FlvLevelUpNotifyList`.
#
# **This is what makes the RANK UP splash appear.** PanelEvilUp.OnPanelDirty pops one
# entry off that list per invocation and shows it; on an EMPTY list it closes the panel
# immediately instead -- which is why the splash was only ever a brief flash. Nothing
# else fills the list, and the client cannot infer it, so the splash is entirely ours to
# trigger. One message per rank crossed.
CHAR_RPLY_FLV_REWARDS = 563
# PlayerChatRoom. The lobby polls `get_pmsg_list` (339) every ~10s from the UpdateGChat
# coroutine, which is by far the noisiest thing on the wire -- 14575 unanswered in the
# log before this. RequestServerGetPublicList (0x18F4764) sends intargs=[GChatTimestamp];
# ReviceServerPublicMsgList (0x18F22A0) takes strargs = a list of ChatMsgInfo JSON.
CHATROOM_SERVER, CHATROOM_CLIENT = 0x3A6083E0, 0x3BCF0C76
CHATROOM_REQ_PUBLIC_LIST, CHATROOM_RPLY_PUBLIC_LIST = 339, 769
# PlayerGuild. Requests are GuildRpcServerCmd, replies GuildRpcClientCmd; the two
# enums do NOT pair up by a fixed offset, so each is named here.
GUILD_SERVER, GUILD_CLIENT = 0x92F719BA, 0x9358962C
GUILD_REQ_SYNC, GUILD_RPLY_SYNC = 272, 528
GUILD_REQ_CREATE, GUILD_RPLY_CREATE = 273, 529
GUILD_REQ_QUIT, GUILD_RPLY_QUIT = 278, 534
GUILD_REQ_DISBAND, GUILD_RPLY_DISBAND = 279, 535
GUILD_REQ_RECOMMEND, GUILD_RPLY_RECOMMEND = 304, 560
GUILD_REQ_SEARCH, GUILD_RPLY_SEARCH = 305, 561
GUILD_REQ_MEMBER_LIST, GUILD_RPLY_MEMBERS = 306, 562
GUILD_REQ_EDIT, GUILD_RPLY_EDIT = 308, 565
GUILD_REQ_SETTING, GUILD_RPLY_SETTING = 309, 566
# GuildRpcServerCmd calls 310 `sign`, but the only sender is
# `PlayerGuild.RequestServerInfoUpdate` -- PanelGuild.onActive fires it on every open.
# It carries intargs=[signSum[0]] and has TWO replies: 577 refreshes signSum (event
# INFO_UPDATE), 567 pops the "you received" item list for freshly crossed tiers.
GUILD_REQ_SIGN = 310
GUILD_RPLY_SIGN_REWARD, GUILD_RPLY_SIGN = 567, 577
GUILD_REQ_CARD_INFO, GUILD_RPLY_CARD_INFO = 311, 593
# The catch-all. `case 0xFFFF` in OnClientCmdReceived is the ONLY branch that calls
# PanelLoadingWaiting.Close, so every request we decline must come back through here
# or the panel's block overlay stays up forever (the same class of freeze the
# soulmirror work hit). intargs[0] is a GuildRpcErrno.
GUILD_RPLY_ERROR = 65535
# Requests that need someone else to exist. apply/apply_cancel are unreachable while
# we always answer sync with "in a guild" or "no guild, and the recommend list is
# empty"; check/kick/set_rank need a second member. Answering them as errors is
# honest AND unblocks the UI.
GUILD_REQ_APPLY, GUILD_REQ_APPLY_CANCEL = 274, 275
GUILD_REQ_CHECK, GUILD_REQ_KICK, GUILD_REQ_SET_RANK = 276, 277, 280

# PlayerChallenge -- the Guild Weekly boss. A separate subsystem from Guild; see
# player_state.challenge for the full start-of-fight sequence.
CHALLENGE_SERVER, CHALLENGE_CLIENT = 0xD6EDDBC0, 0xD7425456
CHALLENGE_REQ_SYNC, CHALLENGE_RPLY_SYNC = 272, 784
# RequestServerChallengeFight(mode, use_bc) sends intargs = **[use_bc, mode]** in that
# order, where mode is the difficulty 1..4. There is no stage id and no reply command
# that starts a battle -- the panel is the ordinary PanelBattlePreparation, so the
# ordinary EXECUTE_SUCCESS + server-start pair is what moves it.
CHALLENGE_REQ_FIGHT = 528
CHALLENGE_RPLY_REWARD_GET = 785
CHALLENGE_RPLY_BATTLE_END = 786          # intargs must be EXACTLY [dmg, bonus, total]
CHALLENGE_REQ_RANK_GUILD, CHALLENGE_RPLY_RANK_GUILD = 544, 801
CHALLENGE_RPLY_RANK_TOP, CHALLENGE_RPLY_LOGS = 800, 802

# (index, cmd) -> name, for requests that have NO reply command in the client enums.
# These are genuinely fire-and-forget; logging them as "no handler" implied a gap that
# does not exist. GeneralRpcServerCmd.DeviceInfo (339) sends
# intargs=[2,0,3,4,1] / strargs=[model, device hash, "2.2.7"] at login and there is no
# DeviceInfo in GeneralRpcClientCmd at all.
FIRE_AND_FORGET = {
    (0x4DB7FD4B, 339): "General.DeviceInfo",
}

# The cast-list panel-hang set, all from the same enums.
CHAR_REQ_LOCK, CHAR_RPLY_LOCK = 276, 532                  # padlock toggle
CHAR_REQ_CHAR_MAX, CHAR_RPLY_CHAR_MAX = 277, 533          # roster CAPACITY, not "max lv"
CHAR_REQ_DECOMPOSE, CHAR_RPLY_DECOMPOSE = 292, 548        # cast -> soulfrag materials
CHAR_RPLY_DECOMPOSE_FAIL = 597
CHAR_REQ_SET_SORT = 312                                   # no reply cmd exists
CHAR_REQ_REMOVE_ALL_FORM, CHAR_RPLY_REMOVE_ALL_FORM = 321, 577
# Equipping starshards. There is no `char_wear_rune` in CharRpcClientCmd -- the reply is
# `update_equip`, which carries the cast's whole rebuilt equips array. See the notes on
# ps.wear_runes for why the length must be exactly ps.CHAR_EQUIP_SLOTS + 1.
CHAR_REQ_WEAR_RUNE, CHAR_RPLY_UPDATE_EQUIP = 295, 549
# 296/297 share the 549 reply -- all three wear cmds rebuild the same 18-slot array.
# **Their strarg orders differ**, which is easy to get backwards:
#   295 char_wear_rune      strargs = [...6 rune slots..., char_uid]   (uid LAST)
#   296 char_wear_soulfrag  strargs = [equip_uid, char_uid]  intargs = [slot index]
#   297 char_wear_bloodpact strargs = [char_uid, equip_uid]  (uid FIRST) no intargs
CHAR_REQ_WEAR_SOULFRAG = 296
CHAR_REQ_WEAR_BLOODPACT = 297
# Break artwork. 308's reply is NOT an echo -- it wants [charId, skinType] and no
# strargs; 309's IS. See the notes above ps.unlock_skin.
# The two lobby icons. 304's reply echoes its single strarg; 305's takes only TWO
# intargs (id, state) even though the request sends three (group, id, state).
CHAR_REQ_SET_HELPER, CHAR_RPLY_SET_HELPER = 304, 560
CHAR_REQ_SET_SHOWGIRL, CHAR_RPLY_SET_SHOWGIRL = 305, 561
CHAR_REQ_UNLOCK_SKIN, CHAR_RPLY_UNLOCK_SKIN = 308, 565
CHAR_REQ_SET_SKIN, CHAR_RPLY_SET_SKIN = 309, 566
# PlayerBackpack.HandleBackpackChagne -- the only cmd that dispatches BackpackEvent 1,
# which is what already-open panels (e.g. the gift list) refresh on.
BACKPACK_RPLY_CHANGE = 145
# BackpackRpcCmd.query_box_list / query_box_rply -- tapping a BOX item (item._class 2)
# opens PanelItemInfo and asks what is inside it.
BACKPACK_SERVER = 0xC50AB056        # client -> server
BACKPACK_REQ_QUERY_BOX, BACKPACK_RPLY_QUERY_BOX = 129, 130
# Starshard upgrade. The rply is a bare ack (HandleEnchantGemRply is a single RET);
# BackpackChange is what actually updates the client.
BACKPACK_REQ_ENCHANT_GEM, BACKPACK_RPLY_ENCHANT_GEM = 99, 100
# Soulmirror upgrade. Same shape as the gem one: SendEnhanceSoulFragReq(itemUID, cnt).
BACKPACK_REQ_ENHANCE_SOULFRAG, BACKPACK_RPLY_ENHANCE_SOULFRAG = 113, 114
# Bloodpact enhance. HandleEnhanceBloodpactRply (0x18EC594) is a single RET, so 259 is a
# bare ack like the gem reply -- NOT payload-carrying like the soulmirror one (114).
BACKPACK_REQ_ENHANCE_BLOODPACT, BACKPACK_RPLY_ENHANCE_BLOODPACT = 258, 259
# Forge / "transcribe". HandleMixBloodpactRply (0x18EC598) is NOT a stub: it requires
# intargs[0] == 1 (otherwise it pops an error dialog), and the request opens a
# PanelWaitingBlock, so leaving 260 unanswered hangs the UI until restart.
BACKPACK_REQ_MIX_BLOODPACT, BACKPACK_RPLY_MIX_BLOODPACT = 260, 261
# Dismantle. Reply is DATA-carrying: strargs[0] is a List<List<uint>> of [itemId, amount]
# pairs that HandleDecomposeBloodpactRply turns into the reward popup.
BACKPACK_REQ_DECOMPOSE_BLOODPACT, BACKPACK_RPLY_DECOMPOSE_BLOODPACT = 262, 263
# Soulmirror dismantle -- the SOULMIRRORS panel's Recycle button. Same idea as the
# bloodpact one but a DIFFERENT reply shape: 120 carries its reward list in **intargs**,
# not a JSON strarg. SendDecomposeSoulFragReq (0x18E9100) opens a PanelWaitingBlock and
# only HandleDecomposeSoulFragRply closes it, so an unanswered 119 freezes the game
# behind a modal blocker -- restart is the only way out.
BACKPACK_REQ_DECOMPOSE_SOULFRAG, BACKPACK_RPLY_DECOMPOSE_SOULFRAG = 119, 120
# Soulmirror fuse ("transmute"). SendTransmuteSoulFragReq (0x18E913C) is the same
# uids-in-strargs, PanelWaitingBlock-first shape as 119 -- so this one freezes the client
# too when unanswered. 118 is NOT 120 though: it reads intargs[1]/[2] for ONE item and
# throws ArgumentOutOfRange if fewer than 3 ints arrive, where 120 loops over pairs and
# tolerates an empty list.
BACKPACK_REQ_TRANSMUTE_SOULFRAG, BACKPACK_RPLY_TRANSMUTE_SOULFRAG = 117, 118
# The padlock, shared by every equipment family (runes / soulmirrors / bloodpacts).
BACKPACK_REQ_EQUIP_LOCK, BACKPACK_RPLY_EQUIP_LOCK = 105, 106
# BackpackRpcCmd.DropItemRply -- "here is everything you just received", the ONE
# message that can show a multi-item popup. HandleDropItemRply (0x18EB9DC) needs
# EXACTLY ONE strarg, a `Dictionary<int,int>` of item id -> count, and builds one
# ItemStruct per entry into a single ItemPopupInfo. Reply 513 cannot do this: it reads
# intargs[2]/[3], a single pair, with no loop.
BACKPACK_RPLY_DROP_ITEM = 24
BACKPACK_CHANGE = 145


_shop_version = 0


def shop_version():
    """A ShopVersion that always differs from the one the client is holding.

    HandleLoginSync bails out of the whole rebuild when the incoming version equals
    PlayerShop.ShopVersion, so a constant value means the second and later syncs are
    no-ops -- including the one the store panel itself sends on open."""
    global _shop_version
    _shop_version += 1
    return _shop_version


def stage_execute_reply():
    """PlayerStage.HandleExecuteReplyCmd reads NO args -- it just raises
    StageEventType.EXECUTE_SUCCESS. Without it the client sits on "Data loading"
    forever after you pick a stage."""
    return uint64_msg(PLAYER_STAGE, STAGE_RPLY_EXECUTE, [], [])


def karma_reward_msgs(state, karma):
    """Syncs for whatever a Karma rank-up just paid -> [encoded rpc, ...].

    `grant_karma` stashes the paid lines on the karma dict as `_paid`.

    **The Rank Bonus is MAILED**, which the rank-up splash states outright (text 115605,
    "Sent to mailbox"). So the sync that matters is the MAIL one -- the balances have not
    moved yet and will not until the player claims. Without this the mail arrives with no
    unread badge, so nothing on screen suggests there is anything to collect.

    The bucket pushes below are kept because they cost nothing when the buckets are
    empty and they cover any future rank bonus routed straight to the account.
    """
    paid = (karma or {}).get("_paid") or []
    rows = (karma or {}).get("_rows") or []
    if not paid and not rows:
        return []
    # **The 563s go LAST.** `PanelEvilUp.OnPanelDirty` consumes exactly ONE queued row
    # per dirty pass and CLOSES the panel on a pass that finds the queue empty. So any
    # message that lands after the splash opens and re-dirties the panel eats the next
    # row -- with a single rank crossed that is one show followed immediately by a
    # close, which is the "banner flashes then vanishes" symptom. Emitting the mail and
    # bucket syncs first keeps the queue as the last thing to change.
    out = []
    if paid:
        out.append(uint64_msg(PLAYER_MAIL, MAIL_RPLY_UNREAD,
                              [0, ps.unread_mail_count(state), 0], []))
        buckets = {ps.item_bucket(iid) for iid, cnt in paid if iid and cnt}
        if "currency" in buckets:
            out.append(sint_msg(0xBC8FDA7C, 512, [], [ps.currency_json(state)]))
        if "char" in buckets:
            # A cast, a Bunrei or a skill book lands in the ROSTER now (grant_reward
            # routes `_action 1` there); the Cast List only refetches on login, so
            # without this push the reward popup plays and nothing appears.
            out.append(uint_msg(0x771EA36E, 528, [1, 1], [ps.char_json(state)]))
        if "backpack" in buckets:
            out.append(backpack_msg(84, [1],
                                    [ps.backpack_json(state, ps.BP_STORAGE_NORMAL)]))
        if "energy" in buckets:
            out.append(uint_msg(0xAE487D79, 512, [], [ps.energy_json(state)]))
        if "equipment" in buckets:
            out.append(backpack_msg(BACKPACK_CHANGE, [0],
                                    [ps.backpacks_all_json(state,
                                                           {ps.BP_STORAGE_EQUIPMENT}),
                                     ps.backpack_info_json(state)]))
    out += [uint_msg(PLAYER_CHAR, CHAR_RPLY_FLV_REWARDS, [int(r)], []) for r in rows]
    return out


class _BattleMsg(bytes):
    """A battle push that remembers what it was built from.

    Same trick as _BpMsg. It lets battle_inspector show the outgoing payload without
    reverse-parsing the encrypted wire, and lets it REBUILD a message after the payload
    is edited.
    """
    cmd = None
    intargs = ()
    strargs = ()


def battle_msg(cmd, intargs=(), strargs=()):
    """PlayerBattleClientCmdRT.build is shape B: uint32[0][0]=cmd, sint32[0]=args,
    string[0]=strargs."""
    msg = _BattleMsg(sint_msg(bt.BATTLE_CLIENT_INDEX, cmd, intargs, strargs))
    msg.cmd, msg.intargs, msg.strargs = cmd, list(intargs), list(strargs)
    return msg


def start_battle_msg(battle):
    """cmd 1505 -> PlayerBattle.HandleServerStart. EXECUTE_SUCCESS alone only gets
    the client to start loading the battle scene; this is the handoff it then waits
    for, and the one that finally closes the "Data loading" overlay."""
    return battle_msg(bt.CMD_SERVER_START, [], [battle.battle_datas_json()])


def battle_sync_reply(st):
    """PlayerBattle.HandleSyncCmd (cmd 0x709=1801)'s reply, driven by whether this
    account has a saved in-progress battle (ps.saved_battle) -- decompiled from
    PlayerBattle.HandleSyncCmd (0x168a81c) AND AskBattleReconnect (0x168b67c), 2.2.7.

    reconnectCase (intargs[0]) has THREE meanings, not two -- easy to misread on a
    first pass (an earlier version of this function did, and shipped it, before a
    live device test showed no dialog ever appeared and this got re-checked):

      0 : no reconnect state. Ordinary sync.
      1 : "you have a LIVE battle -- rejoin?" AskBattleReconnect shows the actual
          interactive confirm dialog here, wired to CB_Reconnect (sends
          REQ_RECONNECT/0x2BD with intargs=[1]) and CB_ReconnectCancel (same RPC,
          intargs=[0]) -- battle_replies() already answers accept by replaying the
          start_battle_msg handoff a fresh stage entry uses. HandleSyncCmd's early
          return path (`if (v16 != 2) { dispatch SERVER_SYNC; return; }`) covers
          this case too, so it needs NOTHING beyond intargs[0]/[1] -- no stage id,
          no rune list, no strargs at all.
      2 : "a battle you were in already RESOLVED while you were gone." NOT a rejoin
          prompt -- AskBattleReconnect calls `PanelUtil.LaunchPanel("battle/
          panel_battle_result")` directly and clears reconnectCase back to 0, no
          confirm, no CB_Reconnect involved. THIS is the case that needs
          intargs[2]=CurStageID, intargs[3]=CurRuneIndex, strargs=[rune list JSON,
          price list JSON] -- they populate the result screen, not a live rejoin.
          We have no use for this case (we never let a battle "resolve while the
          player was gone" -- REQ_BATTLE_END only fires from a connected client).

    intargs[1] = battleType, read whenever intargs.size >= 2 -- picks which confirm-
    dialog string case 1's prompt shows (indexed battleType-1 into a 5-entry table;
    out of range falls back to a generic string 10064). We only ever resume a stage/
    campaign fight, so a fixed 1 is fine either way.
    """
    saved = ps.saved_battle(st) if st else None
    if not saved:
        return [sint_msg(0xFBC2FA08, 1801, [0], [])]
    return [sint_msg(0xFBC2FA08, 1801, [1, 1], [])]


def build_sync_replies(st):
    """Sync payloads are rendered from the persisted account state so that
    currency, stamina, characters and progress survive restarts and can be
    mutated by gameplay handlers."""
    return {
        # cmd 83 (HandleBackpackInfosRply) only stashes strargs[0] into syncBpInfosJson,
        # which SetBackpackInfo later parses as List<List<int>> -- so it must be a JSON
        # array, not an object, and it must be POSITIONALLY complete: entry i becomes
        # BackpackType i+1 and CheckAndShowReadyGoMsg looks up types 1/4/8 with no
        # containment check. Send it before the sub-backpacks.
        (0xC50AB056, 81): ("PlayerBackpack",
                           [backpack_msg(83, [], [ps.backpack_info_json(st)])] +
                           [backpack_msg(cmd, [1], [ps.backpack_json(st, cmd - 83)])
                            for cmd in (84, 85, 86, 87)]),
        # PlayerBattle.HandleSyncCmd (cmd 0x709=1801) -- see battle_sync_reply for the
        # reconnectCase wire contract this advertises whenever ps.saved_battle(st)
        # has something to offer. REQ_BATTLE_SYNC's own docstring explains why the
        # dispatch loop must never route this (index, cmd) pair to battle_replies.
        (bt.BATTLE_SERVER_INDEX, bt.REQ_BATTLE_SYNC): ("PlayerBattle",
                                                       battle_sync_reply(st)),
        # PlayerCurrency.HandleSyncCmd (cmd 512) deserializes strargs[0] into
        # Dictionary<CurrencyType,uint> and then raises CurrencyEventType.CURRENCY_SYNCED=1.
        (0xBD2055EA, 256): ("PlayerCurrency", [sint_msg(0xBC8FDA7C, 512, [], [ps.currency_json(st)])]),
        # PlayerChar.receivedSync (cmd 528) is chunked: intargs[0]=chunk, intargs[1]=total.
        # It appends strargs[0] to tempJsonStr and, when chunk==total, deserializes the
        # accumulated string into the PlayerCharData collection and raises CHAR_SYNCED=1.
        # 567 (sync_id_data) is sent here too, not just in answer to the Soulpedia's
        # request: receivedSyncIDData is what ASSIGNS PlayerCharData.charIDDic, and
        # nothing else does. Without it that dictionary stays null for the whole
        # session until the player happens to open Soulpedia, and every handler that
        # walks it throws -- receivedUpdateFriendly (552, the karma push after a gift)
        # dereferences it unconditionally, which is the `event execution error,
        # message=Object reference not set` logged on every single gift.
        (0x76B12CF8, 272): ("PlayerChar",
                            [uint_msg(0x771EA36E, 528, [1, 1], [ps.char_json(st)]),
                             uint_msg(0x771EA36E, 567, list(ps.book_progress(st)),
                                      [json.dumps(ps.char_id_table(st),
                                                  separators=(",", ":"))])]),
        # PlayerEnergy.HandleSyncCmd (cmd 512) deserializes strargs[0] into EnergySyncData
        # and immediately uses its `energies` dict (LuaTableConverter, key "energies") to
        # build Dictionary<EnergyType,Energy>, so the key must be present.
        (0xAFE7F2EF, 256): ("PlayerEnergy",
                            [uint_msg(0xAE487D79, 512, [], [ps.energy_json(st)])]),

        # --- remaining subsystems -------------------------------------------------
        # Reply cmd is consistently servercmd + 0x100 where the ranges allow it. The arg
        # INDICES below come from decompiling each handler (which m_Items[N] it reads);
        # the JSON shapes are first-pass and get corrected from the client's very
        # specific deserialization errors.
        # The uid in here is not cosmetic: PlayerBattle.HandleJudge only acts when its
        # strargs[0] equals PlayerGeneral.Uid, so an empty general sync means the
        # battle can never hand control to the player.
        (0x4DB7FD4B, 256): ("PlayerGeneral",
                            [uint_msg(0x4C1872DD, 512, [], [ps.general_json(st)])]),
        (0x4DB7FD4B, 257): ("PlayerGeneralTutorial",
                            [uint_msg(0x4C1872DD, 513, [], [])]),
        # HandleSyncGameRuleCmd (514) deserializes strargs[0] into
        # GeneralSyncGameRuleData and then walks FIVE List<string> fields with no null
        # check, building a List<Decimal> from each. "{}" deserializes fine but leaves
        # them null, so the first one threw the NullReference that had been sitting in
        # the login log since the beginning -- StackCore.poll swallowed it, which is
        # why it never had a stack trace. Empty arrays satisfy the loops (they exit on
        # size 0); the real magnification tables were live-ops data we do not have.
        # The wire keys are snake_case and do NOT match the C# field names.
        (0x4DB7FD4B, 259): ("PlayerGeneralGameRule",
                            [uint_msg(0x4C1872DD, 514, [], [ps.game_rule_json()])]),
        # PlayerLevel uses the DataSegment<T> chunking protocol (Game.Player.Common):
        # Recover() is a state machine -- the FIRST string is a header parsed as a JSON int
        # giving the number of data segments, and the next N strings are the payload, which
        # get concatenated and deserialized once N have arrived (RecoverData). Only then is
        # IsRecovered set and the event dispatched; sending just the header returns silently,
        # which is why Level sat in "still in syncing" with no error at all.
        (0x7FDE8871, 256): ("PlayerLevel", [
            uint_msg(0x7E7107E7, 512, [], ["1"]),                  # header: 1 data segment
            # levels is keyed by the LevelSetting uid, which LevelDefine..cctor sets to
            # "player_level" for LevelType.Player(1). An empty dict makes
            # PlayerLevel.GetUniqueLevel throw "level type 'Player' not found" from
            # UIMainTitleList.OnLevelUpdate as the main panel builds.
            uint_msg(0x7E7107E7, 512, [], [ps.level_json(st)]),     # LevelSyncData
        ]),
        # OFA: 257 reads strargs[0..1], 258 reads intargs[0]+strargs[0],
        # 259 reads intargs[0]+strargs[0..3].
        # strargs[0] = List<OFABannerData> -> StaticBannerDic (keyed by `id`, a
        # `oneforall` row); strargs[1] = QuestToOFAMapping, which UIMainAdBanner counts
        # for the lobby banner strip. See player_state.OFA_ENTRIES.
        (0xAE866295, 1): ("PlayerOFA",
                          [uint_msg(0xAF29ED03, 257, [],
                                    [ps.ofa_static_banner_json(),
                                     ps.ofa_quest_map_json()])]),
        # 258 is the EVENT banner list. It is NOT cosmetic: RefreshGroupedDic buckets it
        # by the `oneforall` row's `_group`, and that grouping is what gates the lobby
        # roulette button. See player_state.OFA_EVENT_ENTRIES.
        (0xAE866295, 2): ("PlayerOFA2",
                          [uint_msg(0xAF29ED03, 258, [0],
                                    [ps.ofa_event_banner_json()])]),
        # The lobby's ~10s global-chat poll. Answering with an EMPTY message list is a
        # clean no-op: ReviceServerPublicMsgList (0x18F22A0) walks strargs, and with
        # nothing to walk `obj` stays null and it returns before touching
        # GChatTimestamp or the chat panel. It does deref strargs itself, but
        # make_rpc always emits the wrapper for an empty group, so pop_string_array
        # yields an empty (non-null) list rather than throwing.
        # There is no chat on a single-player server, so an empty list is also correct
        # rather than merely safe.
        (CHATROOM_SERVER, CHATROOM_REQ_PUBLIC_LIST):
            ("PlayerChatRoomPublicList",
             [uint_msg(CHATROOM_CLIENT, CHATROOM_RPLY_PUBLIC_LIST, [], [])]),
        # Guild sync, sent once at login (PlayerGuild.Awake). **intargs[0] is the guild
        # status and it selects the branch** (receivedSync, 0x1954908):
        #   1 -> "in a guild": indexes strargs[0] and runs _deserializeGuildData
        #   2 -> "applying": strargs[0] is a GuildListItem, appended to RecommendList
        #   anything else -> skips strargs ENTIRELY, just sets gStatus and fires
        #                    GuildEvent
        # `HaveGuild()` is `gStatus == 1`. This used to be a hardcoded 0 -- the honest
        # answer while no guild existed -- and is now driven by the account, which is
        # what makes PanelGuild render a guild instead of the create/apply screen.
        # There is no applying state on a single-player server, so 2 never occurs.
        (GUILD_SERVER, GUILD_REQ_SYNC):
            ("PlayerGuild", [uint_msg(GUILD_CLIENT, GUILD_RPLY_SYNC,
                                      [ps.guild_status(st)],
                                      [ps.guild_json(st)] if ps.have_guild(st) else [])]),
        # Stage is chunked like Char and additionally reads intargs[3].
        # Stage is chunked via tempJsonStr like Char (intargs[0]=chunk, [1]=total) and also
        # reads intargs[3]. StageSyncData's LuaTableConverter keys are entrance/stages/
        # bestrec/auto (again nothing like the field names) and must all be present.
        (PLAYER_STAGE_SERVER, STAGE_REQ_SYNC): ("PlayerStage", [stage_sync_msg(st)]),
        # Friend handlers take TWO string lists and walk them in parallel; a
        # non-empty first list with an empty second one indexes out of range. For a
        # new guest both must be empty, which skips the loop and reaches the
        # FRIEND_SYNCED dispatch (raised by cmd 529, ReviceServerFriendsData).
        # The request and reply enums pair up one-for-one -- FriendRpcServerCmd
        # helpers/friends/block_list/social = 272/273/274/275, FriendRpcClientCmd
        # helpers/friends/sync_block_list/social = 528/529/530/531. This table was
        # shifted by one (273->528, 274->529, 275->530), so every sync got the PREVIOUS
        # command's reply and `helpers` (272) went unanswered entirely -- the only
        # remaining "no handler" line in a clean session. Muted until now only because
        # all four payloads are empty pairs of lists.
        (0xB9FABC82, 272): ("PlayerFriendHelpers",
                            [twostr_msg(0xB8553314, 528, [], [])]),
        (0xB9FABC82, 273): ("PlayerFriendFriends",
                            [twostr_msg(0xB8553314, 529, [], [])]),
        (0xB9FABC82, 274): ("PlayerFriendBlock",
                            [twostr_msg(0xB8553314, 530, [], [])]),
        (0xB9FABC82, 275): ("PlayerFriendSocial",
                            [twostr_msg(0xB8553314, 531, [], [])]),
        # Mail cmd 2 reads intargs[1] and strargs[0] before calling SetMailList, which
        # deserializes that string as List<JObject>.
        # Mail waits on MailEventType.CHANGE_MAIL_COUNT = 2, which is raised by cmd 4
        # (set_UnreadMailCount, reads intargs[1]) -- NOT by cmd 2, whose SetMailList only
        # raises RECEIVE_MAIL_LIST = 1. So both messages are required.
        # intargs[1] is dataEnd and MUST be 1: SetMailList buffers the string per request
        # id and only parses the accumulated JSON when it sees 1. [0,0] meant the list was
        # never parsed at all -- invisible while we were sending "[]", fatal once we are
        # not. See player_state.mail_list_json for the "1".."10" element keys.
        (0x925A4AC7, 3): ("PlayerMail", [
            uint64_msg(0x93F5C551, 2, [0, 1], [ps.mail_list_json(st)]),   # MailListRply
            uint64_msg(0x93F5C551, 4, [0, ps.unread_mail_count(st), 0], []),
        ]),
        # Gacha waits on TWO events -- int[2]={17,18} = ROULETTE_DROP_SYNCED and
        # ROULETTE_SYNCED -- NOT GACHA_SYNC(1). Those come from cmds 305/306
        # (ReceiveSyncRouletteDrop reads strargs[0..1], ReceiveSyncRoulette strargs[0]).
        # ReceiveSyncGacha: strargs[0] = List<UnlimitGachaBox>, intargs = [TimeStamp,
        # PassSpLock]. It ends with PanelLoadingWaiting.Close(), so an exception here
        # leaves the gacha screen stuck on "Data Loading...". "[]" gave the panel an
        # empty box list to index.
        (0x5A8E8551, 1): ("PlayerGacha",
                          [uint_msg(0x5B210AC7, 257, [1, 1], [ps.gacha_json(st)])]),
        # Roulette. "{}" here left GetRouletteInfo returning null, which made
        # MenuBtnUpdater.UpdateRoulette bail before it could disable the second lobby
        # button -- the two-roulette-icons bug. See player_state.roulette_info_json.
        (0x5A8E8551, 49): ("PlayerGachaRouletteDrop",
                           [uint_msg(0x5B210AC7, 305, [],
                                     [ps.roulette_datas_json(),
                                      ps.roulette_bonus_datas_json()])]),
        (0x5A8E8551, 50): ("PlayerGachaRoulette",
                           [uint_msg(0x5B210AC7, 306, [],
                                     [ps.roulette_info_json(st)])]),
        # Shop's cmd 514 falls through to the "Unknown RPC cmd" path -- HandleLoginSync is
        # case 515. (Stacked case labels made 514/515 look like one handler.) It reads
        # strargs[0] as List<List<int>> -- the shop list, one [id, begin, end] row per
        # shop -- and strargs[1] as Dictionary<int,Dictionary<int,Dictionary<int,int>>>
        # (FreeGoodsDic). Those two were transposed in this comment before; see
        # player_state.shop_json for the full read-out.
        # intargs[1] is ShopVersion and it MUST NOT be 0. HandleLoginSync compares it
        # against PlayerShop.ShopVersion (which starts at 0) and, on a match, skips the
        # entire re-init -- leaving `_shopDic` NULL. That null then blows up far away:
        # AnalysisQuest calls CheckPreCase for every incomplete quest, 288 quests carry
        # `_pre_case 6`, and PlayerShop.GetLimitShopGoodsHasBuy dereferences _shopDic on
        # its first line. That NullReference aborted AnalysisQuest before QuestSort,
        # which is what left the goal-quest list unsorted and pinned the Goal panel to
        # step 210.
        # NOTE cmd 259 is NOT handled here -- it needs the request's intargs, which this
        # table cannot see. See the dedicated SHOP_REQ_SYNC branch in the dispatcher.
        # Ranking waits on RANKING_OLD_DATA_SYNCED = 17, raised by cmd 530
        # (HandleRankingOldDataSyncReply) -- not by 529. It bails unless intargs has
        # EXACTLY 5 entries and strargs EXACTLY 1 (strargs[0] = LastSeasonGroupID).
        (0xB7C131D3, 274): ("PlayerRanking",
                            [sint_msg(0xB66EBE45, 530, [0, 0, 0, 0, 0], ["0"])]),
        # PlayerQuest is NOT part of the login sync set -- the client asks for it from
        # PlayerStage.HandleSyncReplyCmd, which calls PlayerQuest.SendSyncCmd() right
        # after installing the stage data. Leaving it unanswered is why cmd 272 was
        # repeating in the log forever, and why the newbie tutorial could never get
        # past the 1-1 clear (see player_state.complete_stage_quests).
        (PLAYER_QUEST_SERVER, QUEST_REQ_SYNC): ("PlayerQuest",
                                                [quest_sync_msg(st)]),
        # PlayerLoginBonus asks with cmd 1 and wants cmd **17** back -- NOT 257; this
        # subsystem ignores the usual servercmd+0x100 convention (its switch is
        # 17/19/33/49). Build layout A, and HandleSyncCmd bails unless strargs has
        # EXACTLY one entry. Left unanswered this is the `Request LoginBonus` /
        # `DoSyncBonusData` timeout pair in logcat. See player_state.login_bonus_json.
        (PLAYER_LOGINBONUS_SERVER, LOGINBONUS_REQ_SYNC): (
            "PlayerLoginBonus",
            [uint64_msg(PLAYER_LOGINBONUS, LOGINBONUS_RPLY_SYNC, [],
                        [ps.login_bonus_json(st)]),
             uint64_msg(PLAYER_LOGINBONUS, LOGINBONUS_RPLY_RETURN_SYNC, [], []),
             # cmd 18 (DailyBonusRply) reads strargs[0] and strargs[1] UNCONDITIONALLY
             # -- both are indexed before any length check beyond the bounds assert, so
             # an empty list throws ArgumentOutOfRangeException ("Parameter name: index")
             # straight out of the handler. That aborts the whole login flow: the next
             # thing in logcat is `登錄流程Sync逾時,請確認流程DoSyncLoginReturnBonusData
             # 是否有異常`, and WaitReturnLoginDataSync is never cleared, so the client
             # re-requests the login bonus on a timer forever.
             #
             # "" is the client's own sentinel for "no data" (it compares each entry to
             # the empty string and nulls the corresponding list instead of running it
             # through JsonSerializationUtil), so two empty strings is the correct way
             # to say we have no daily bonus rather than a placeholder. With real data
             # they are List<List<int>>: [0] = CurrentDataList, [1] = NextDataList.
             # intargs stay [isLast, count, nextTime] and are read at 0/1/2.
             uint64_msg(PLAYER_LOGINBONUS, LOGINBONUS_RPLY_DAILY, [0, 0, 0],
                        ["", ""])]),
    }


# `_book` 8 -- the 28 Guild Weekly stages, 7 bosses x 4 tiers. `PlayerBattle.IsBossStage`
# (0x1688034) reads this very column, and `TurnEndState.OnWaveEnd` tests it BEFORE it
# looks at the battle type: a boss stage ends in GameWinState, an ordinary one in
# GameLoseState. That is why losing a story fight exits cleanly and losing a guild fight
# did not.
BOSS_BOOK = 8


def battle_end_reward(battle, state):
    """PlayerStage EndReward (cmd 23) -> HandleEndReward, which deserializes one
    string into a BattleReward and hands it to the results panel as
    PlayerBattle.RewardData.

    BattleReward is built through .ctor(List<List<int>> item_list, int[]
    caseParamsToOverride): `item_list` MUST be present (a null throws inside the
    ctor) and each entry is read as [_, item id, count] -- the ctor bounds-checks
    `_size > 2` and reads indices 1 and 2, never 0. The other lists come from
    [JsonProperty] names.

    Two reward streams reach this panel, and BOTH have to be granted server-side --
    the popup is display only:
      - Drops     -> `item_list`, the coin icons (see Battle.drops)
      - Ratings   -> the gems beside each condition, whose amounts live in the stage's
                     `_rating_datas` and are paid for the conditions just satisfied
                     (see Battle.rating_rewards). `rating_list` is index-aligned 1/0.
      - Exp Up!   -> `bar_list`, one BarData per party member. The XP curve IS known
                     (Formula.GetCharLVupNeedXP), but how much a stage PAYS is not in
                     the pack, so the amount is ours -- see stage_battle_xp.
    """
    won = battle.wave_cleared()
    drops = battle.drops()
    bars = []
    if won:
        xp = ps.stage_battle_xp(battle.stage, battle.wave_max)
        bars = ps.grant_battle_xp(
            state, ps.battle_team(state, int(state.get("battle_team_index", 0))), xp)
        if bars:
            ups = [b for b in bars if b["lv"] > b["olv"]]
            log(f"    -> battle xp: +{xp} each to {len(bars)} party members"
                + (f", {len(ups)} levelled up" if ups else ""))
    # **XP first, ratings second.** Rating kind 5 is "Level Up", which is only knowable
    # once the clear's XP has been applied -- reading the flags before this point made
    # that condition permanently false.
    battle.levelled = any(b["lv"] > b["olv"] for b in bars)
    # Ratings are one-time per condition: pay only what this run newly earned, judged
    # against the mask already stored for the stage.
    earned_before = int(state["stages"].get(str(battle.stage_id)) or 0) if state else 0
    rating_rewards = battle.rating_rewards(earned_before) if won else []
    reward = {
        # index 0 is unread by the ctor; 1 keeps it looking like the gacha rows
        # Element [0] is ignored by BattleReward..ctor (it reads [1]=id, [2]=count), so
        # a rune drop shows its display item here and grants the real piece below.
        "item_list": [[1, d.display_item, d.count] if isinstance(d, bt.RuneDrop)
                      else [1, d[0], d[1]] for d in drops],
        "itembonus_list": [],
        "bar_list": bars,
        # ALWAYS rating_flags(), never [] -- on a loss it is four honest zeros.
        # `CheckAppsFlyer` reads rating_list[3] unconditionally from OnClickResultEnd,
        # so a short list turns the Tap to End button into an ArgumentOutOfRange throw
        # on every tap and the battle can never be exited. Caught live on a guild wipe
        # (stage 1000037, 2026-09-20 logcat): the panel rendered, the score banked,
        # and the tap "did nothing" because each one died before QuitBattle.
        "rating_list": battle.rating_flags(),
        "helper_uid": "",
    }
    msgs = [uint64_msg(PLAYER_STAGE, STAGE_RPLY_END_REWARD, [],
                       [json.dumps(reward, separators=(",", ":"))])]
    if won:
        buckets = set()
        # A temple clear offers a CHOICE of shards; every other stage grants outright.
        rune_pick = [] if bt.starshard_temple_tier(battle.stage_id) else None
        for d in drops:
            if isinstance(d, bt.RuneDrop):
                # A starshard is an equipment INSTANCE, not a stackable item: it goes
                # into storage 2 with its own uid and rolled attr, which is what makes
                # it show up in the Starshards list.
                #
                # **On a Starshard Temple stage the drops are CANDIDATES, not prizes.**
                # The panel is titled "Starshards Select": the player is shown them and
                # keeps ONE. Roll now (the panel prints the attributes) and hold the
                # grant until cmd 508 says which.
                if rune_pick is not None:
                    e = ps.roll_rune(state, d.item_id, d.slot, d.level, d.enhance,
                                     reserved=rune_pick)
                    rune_pick.append(e)
                    continue
                r = ps.grant_rune(state, d.item_id, d.slot, d.level, d.enhance)
                log(f"    -> starshard: item {d.item_id} slot {d.slot} "
                    f"lv {d.level} uid {r['uid']}")
                buckets.add("equipment")
                continue
            buckets.add(ps.grant_reward(state, d[0], d[1]))
        for iid, cnt in rating_rewards:
            buckets.add(ps.grant_reward(state, iid, cnt))
        if drops or rating_rewards:
            log(f"    -> rewards: drops {drops}, rating {rating_rewards} "
                f"(turns {battle.round}, deaths {battle.deaths})")
        # The grant is only real once the client is told: currency/backpack are cached
        # from the login sync and nothing on the results panel updates them.
        if "currency" in buckets:
            msgs.append(sint_msg(0xBC8FDA7C, 512, [], [ps.currency_json(state)]))
        if "char" in buckets:
            # A cast, a Bunrei or a skill book lands in the ROSTER now (grant_reward
            # routes `_action 1` there); the Cast List only refetches on login, so
            # without this push the reward popup plays and nothing appears.
            msgs.append(uint_msg(0x771EA36E, 528, [1, 1], [ps.char_json(state)]))
        if "backpack" in buckets:
            msgs.append(backpack_msg(84, [1],
                                     [ps.backpack_json(state, ps.BP_STORAGE_NORMAL)]))
        if "equipment" in buckets:
            # Storage 2 = StorageEquipment, the Starshards inventory. The bare storage
            # sync (85) carries the list but NOT the info rows the "Inventory n/999"
            # counter reads, so a battle drop left the counter behind -- same defect
            # the auto-play and rune-select paths already avoid by sending 145.
            msgs.append(backpack_msg(BACKPACK_CHANGE, [0],
                                     [ps.backpacks_all_json(
                                         state, {ps.BP_STORAGE_EQUIPMENT}),
                                      ps.backpack_info_json(state)]))
        # The tutorial fight also hands over Jacqueline, and she is NOT listed on the
        # results panel -- she just appears in the roster afterwards. Guarded on owning
        # her already so replaying 1-1 does not keep minting copies.
        if (battle.stage_id == NEWBIE_STAGE_ID
                and not any(e["id"] == TUTORIAL_GIFT_CHAR
                            for e in state["roster"].values())):
            ps.add_char(state, TUTORIAL_GIFT_CHAR,
                        lv=TUTORIAL_GIFT_LV, star=TUTORIAL_GIFT_STAR)
            msgs.append(uint_msg(0x771EA36E, 528, [1, 1], [ps.char_json(state)]))
            log(f"    -> tutorial gift: char {TUTORIAL_GIFT_CHAR} "
                f"{TUTORIAL_GIFT_STAR}* lv{TUTORIAL_GIFT_LV}")
        # Record the clear so progress persists -- and so the forced newbie tutorial
        # does not run again on a replay (bTutorial keys off this stage's rating).
        # **The rune panel is launched BY cmd 1507, and reads ONLY the list it carries.**
        # HandleRuneListCmd (0x168ABAC) deserializes strargs[0] as
        # List<BackpackItemData> into CurRuneList, takes intargs[0] as CurRuneIndex and
        # strargs[1] as a List<int> price list, then LaunchPanel()s the panel itself.
        # Putting the shards in the end-reward `item_list` (which is what an earlier fix
        # did) does NOT feed that list -- the panel opens with nothing, parks at
        # UpdateResultState(0) and hangs on the empty altar room.
        if rune_pick:
            state["_rune_pick"] = {"stage": battle.stage_id,
                                   "cands": [dict(e) for e in rune_pick]}
            # **intargs[0] is CurRuneIndex and it is 1-BASED.** OnPanelEnable computes
            # `_curSelectRune = base[count-1] + CurRuneIndex - 1`, where base is 1/2/4
            # for 1/2/3 candidates (dword_37037B4). Sending 0 with two candidates gives
            # slot 1 -- the SINGLE-rune layout's slot, which is not active in a two-rune
            # panel: the countdown then writes to a dead label (the button reads "(-s)")
            # and Claim operates on a slot that is not there. 1 selects the first real
            # candidate. The index the client sends BACK is 0-based over the candidates
            # (TransIdx, dword_37037A0), which is what the 508 handler indexes with.
            msgs.append(battle_msg(
                bt.CMD_RUNE_LIST, [1],
                [json.dumps(rune_pick, separators=(",", ":")),
                 json.dumps([0] * len(rune_pick), separators=(",", ":"))]))
            log(f"    -> starshard select: {len(rune_pick)} candidates "
                f"{[e['iid'] for e in rune_pick]}")
        # Accumulate the rating mask rather than claiming all four stars: it is what
        # the stage-select star row shows AND what the next clear checks before paying.
        state["stages"][str(battle.stage_id)] = (earned_before
                                                 | battle.rating_mask())
        # Best clear length, which is what the auto-play panel calls "Stage Clear
        # Record" and multiplies by 10s to estimate a sweep. With `bestrec` empty it
        # reads -1 Turn(s) and the estimate is nonsense.
        ps.record_stage_turns(state, battle.stage_id, battle.round)
        # Credit the "clear any stage of <family> N times" goals (`_case_id` 5). The
        # client cannot re-derive these -- GetQuestValue reads a server counter -- so
        # nothing bumping them left "Complete any Kizuna Quest 1 time" stuck at 0/1 no
        # matter how many Kizuna stages were cleared. quest_sync_msg below carries it.
        # Quests that name THIS stage (case 4) -- "Clear Temple of Starshard Stage 5"
        # and the Note's other Temple steps. Bump the counter so the client offers
        # Collect Reward; marking them complete here would skip the claim and the
        # payout with it (see reconcile_stage_quests).
        done_here = ps.bump_quest_counter(state, ps.QUEST_CASE_CLEAR_STAGE_ID,
                                          case_v1=int(battle.stage_id))
        if done_here:
            log(f"    -> stage-clear quest counters {done_here}")
        cat = ps.stage_category(battle.stage_id)
        touched = ps.bump_stage_category_quests(state, battle.stage_id)
        if touched:
            log(f"    -> stage family {cat}: quest counters {touched}")
        # "Complete 1 battle with full-set <suit> Starshards" (`_case_id` 2006). The
        # party's roster uids come off the player units -- mobs carry none.
        party = [u.uid for u in battle.units.values()
                 if u.team == bt.TEAM_PLAYER and u.uid]
        suited = ps.bump_full_suit_quests(state, party)
        if suited:
            log(f"    -> full-set suit quests: {suited}")
        ps.save(state)
        # The client caches StageSyncData at login, so without this push it does not
        # learn about the clear until the next relaunch -- which is what made the
        # tutorial replay and would now leave the next stage locked. Re-pushing it
        # also makes the client re-request the quest sync by itself
        # (HandleSyncReplyCmd calls PlayerQuest.SendSyncCmd), but send the quest
        # update explicitly too so the ordering does not matter.
        # Account XP. PlayerLevel Update (513) carries ONE Level in strargs[0] and no
        # intargs; the client requires that uid to already exist from the login sync.
        acc_xp = ps.stage_player_xp(battle.stage)
        levelled, old_lv, new_lv = ps.grant_player_xp(state, acc_xp)
        msgs.append(uint_msg(0x7E7107E7, 513, [], [ps.level_update_json(state)]))
        log(f"    -> account xp +{acc_xp}"
            + (f" -- LEVEL UP {old_lv} -> {new_lv}" if levelled else
               f" (lv {new_lv}, {state['level']['xp']}/{state['level']['xp_cap']})"))
        if levelled:
            # A rank-up raises MAX Stamina and pays the "Stamina Recovered" figure, and
            # BOTH live in the energy sync -- the level update (513) carries only the
            # Level row. Without this push the client keeps the cap it was told at login
            # (178 at rank 15 while the server had already moved to 182 at rank 17), so
            # the rank-up screen animates numbers the header then contradicts until the
            # next relaunch.
            msgs.append(uint_msg(0xAE487D79, 512, [], [ps.energy_json(state)]))
            log(f"    -> stamina now {state['energy'][str(ps.ENERGY_ACTION)]['energy']}"
                f"/{state['energy'][str(ps.ENERGY_ACTION)]['cap']} (cap pushed)")
        # Battle XP changed lv/xp on the roster, and charDic is cached from login the
        # same way StageSyncData is -- without this the lobby keeps showing the old
        # levels until relaunch, even though the results panel just animated them.
        if bars:
            msgs.append(uint_msg(0x771EA36E, 528, [1, 1], [ps.char_json(state)]))
        msgs.append(stage_sync_msg(state))
        msgs.append(quest_sync_msg(state))
        log(f"    -> stage {battle.stage_id} cleared (rating pushed)")
    # ---- Guild Weekly -----------------------------------------------------
    # **Outside the `won` branch on purpose.** The Guild Weekly is a damage race, not
    # a clear: the four difficulties exist so that a boss you cannot kill still scores,
    # and PanelBattleResult's Guild page is shown either way. Scoring only wins would
    # make Nightmare -- the tier that pays most -- worth nothing to anyone who cannot
    # one-shot it.
    if ps.is_challenge_stage(battle.stage_id):
        dmg, bonus, total, payouts = ps.finish_challenge(state, battle.damage_sum)
        ps.save(state)
        log(f"    -> guild weekly score: {dmg} damage +{bonus} bonus = {total}"
            + (f", rewards {payouts}" if payouts else ""))
        # EXACTLY three ints -- ChallengeBattleRewardReply tests intargs.Count == 3
        # and drops the whole reply otherwise, leaving the Guild page on stale values.
        msgs.append(sint_msg(CHALLENGE_CLIENT, CHALLENGE_RPLY_BATTLE_END,
                             [dmg, bonus, total], []))
        if payouts:
            # The brackets pay Guild Pt and Coin, both currencies; the result panel
            # does not refresh the header on its own.
            msgs.append(sint_msg(0xBC8FDA7C, 512, [], [ps.currency_json(state)]))
    return msgs


# THE THREE PUSHES THAT REPLACE `PlayerBattle._battleCmd`, and why that is a rule.
#
# `_battleCmd` (PlayerBattle +0x20) is ONE shared field, and `HandleWaveBegin`
# (0x16896C8), `HandleStartTurn` (0x1689FB4) and `HandleAttack` (0x16899EC) each
# `PopulateObject` the incoming json straight into it. Two of them in one reply are read
# in the same frame, so the second overwrites the first before anything has animated it.
# The other pushes do not touch it -- Judge (0x1689260) writes `nowSkillEnable` and the
# cooldowns, WaveEnd (0x168A2FC) writes `CollectorData`, NextWave (0x1689D44) mutates a
# field of `_battleCmd` rather than replacing it -- so they are safe company.
#
# Two Attacks was the Lucifer tutorial freeze. An Attack behind a StartTurn is the same
# collision with different cmds: the out-of-band death's payload is replaced by the
# turn's before the client can play it, and a death the client is never shown is the
# soft-lock the queue exists to prevent. WaveBegin + StartTurn also collides on paper and
# is kept: both are populated from the SAME `battle_cmd_json()`, so the second write is
# idempotent in content, and that pair has opened every wave since the first fight ran.
POPULATES_BATTLE_CMD = frozenset({bt.CMD_WAVE_BEGIN, bt.CMD_START_TURN, bt.CMD_ATTACK})


def play_turn_msgs(battle, target_team):
    """Server-side move for the acting unit -> the CMD_ATTACK messages to send.

    Shared by the enemy turn and player auto-battle; see Battle.auto_move for why
    auto has to be driven from here.
    """
    move = battle.auto_move(target_team)
    if not move:
        # AN EMPTY REPLY HERE IS A SOFT-LOCK, ALWAYS. The client asked for a judge and
        # is parked in SituationJudge, whose OnEnter/OnUpdate/OnLeave are all stubs --
        # it acts only when the server pushes Attack, so sending nothing means it idles
        # until the player force-quits. The one way this was reachable (every living
        # unit gauge-blocked, so no actor and no queue) is fixed in `_roll_turn_order`;
        # the remaining paths need live targets, which REQ_JUDGE has already ruled out
        # via wave_cleared/party_wiped. So this should be unreachable -- and if it is
        # not, the next report must arrive with evidence instead of "it just idles".
        acting = battle.acting_unit()
        alive = {o: u.hp for o, u in battle.units.items() if u.alive}
        log(f"    !! NO MOVE for {acting.order if acting else 'nobody'} "
            f"vs team {target_team} -- order={battle.turn_order} "
            f"wave={battle.wave}/{battle.wave_max} round={battle.round} "
            f"alive={alive} -- answering nothing. Soft-lock signature.")
        return []
    attacker, defender, skill, slot = move
    # Log the SKILL, not just the unit. This said only "auto turn for 104" for as long
    # as auto-battle existed, so a move the AI played left no record of what it cast --
    # a Jack Shall Have Jill that revived three allies was untraceable in a log that
    # recorded every manual cast in full. The callers each logged their own line and
    # none of them had the skill; it lives here, where the move is chosen.
    log(f"    -> {'auto' if target_team == bt.TEAM_ENEMY else 'enemy'} "
        f"{attacker} -> {defender} (slot {slot + 1} = skill {skill})")
    body = battle_msg(bt.CMD_ATTACK, [],
                      [battle.attack_cmd_json(attacker, defender, skill)])
    battle.spend_skill(attacker, slot)
    battle.end_turn()
    # ONE ATTACK PER REPLY -- see battle_replies. `end_turn` runs the next unit's
    # start-of-turn, so a lethal DoT (or an after-action passive kill) lands after
    # `body` was built; it stays QUEUED and goes out on the client's next ask rather
    # than riding behind this move, because a second Attack push arriving while the
    # client is still performing the first is dropped and wedges the fight.
    return [body]


def battle_replies(battle, cmd, intargs, strargs, state=None, uid=""):
    """Answer one client->server battle RPC, and never leave a death unsent.

    AN OUT-OF-BAND DEATH THAT NO REPLY CARRIES IS A SOFT-LOCK. `die` is set nowhere
    else on the wire (see Battle.dot_death_cmds_json), so a unit the server killed
    outside an attack -- a DoT tick, a counter, an after-action rule -- stays standing
    in the client's own ActionOrderList until a message says otherwise. The client then
    waits for a turn from a unit the server has already buried.

    `_pending_dot_deaths` was drained at three hand-picked sites, all of them replies
    that carry an attack: `play_turn_msgs`, REQ_ATTACK, and the wave-end branch below
    (itself added after a device reported the wave-clear case). The two replies that
    carry NO attack -- a manual player turn's Judge, and StartTurn -- drained nothing,
    so a tick that killed an enemy just before the party's turn was never reported.

    FOUND BY AUDIT, NOT BY REPRODUCTION, and the difference matters. The hunt started
    from a device photo -- wave 1/3 idling forever, the turn arrow parked on a frozen,
    poisoned enemy with an empty HP bar, no skill bar to tap -- which is the SHAPE this
    leak produces. It has not been shown to be that photo's cause: 400 fights driven
    through this function left a death queued across a non-attack reply exactly zero
    times, because every writer runs inside `end_turn`, which an attack reply then
    drains. So the hole is real and the fix is right, and the reported hang is still
    unexplained. Do not let this comment stand in for that answer.

    The hole itself is reproduced directly, in test_softlock_invariants: with a death
    queued, REQ_JUDGE answers one message and REQ_START_TURN two, and the queue is
    still full after both.

    So the drain is done HERE, where every battle reply passes, rather than at a fourth
    hand-picked site. Deaths go FIRST for the same reason the wave-end site puts them
    first: the client plays the death and then reads the message that follows, which is
    the order it would have got had the kill landed inside an attack.

    The attack sites used to keep a drain of their own, appended AFTER their attack body.
    That is the bug fixed below: two Attack pushes in one reply is one more than the
    client can take. They now return their attack alone and leave the queue to this.
    """
    _log_client_disagreement(battle, cmd, strargs)
    # A DEATH NEVER WAITS OUT MORE THAN ONE JUDGE. Everything below holds the queue back
    # from a reply that carries an attack, which is right -- but a run of enemy turns is
    # a run of attack-carrying replies, and a death parked behind it leaves the client
    # drawing a unit the server has buried for as long as the run lasts. REQ_JUDGE is the
    # client's own loop and the one ask that can always be answered with a push instead:
    # it performs what it is given and judges again, so handing it the death here costs
    # one round-trip and bounds the wait at one Judge. Deaths only -- a non-fatal tick is
    # cosmetic and its HP is in `sync` either way.
    if cmd == bt.REQ_JUDGE and any(int(d.get("die", 1))
                                   for d in battle._pending_dot_deaths):
        held = battle.dot_death_cmds_json(limit=1)
        if held:
            log(f"    -> out-of-band death answered the judge on its own "
                f"({len(battle._pending_dot_deaths)} more queued); the client will "
                f"ask for StartTurn once it has played it")
            # THE CLIENT DOES NOT JUDGE AGAIN OFF AN ATTACK -- IT ASKS FOR STARTTURN.
            # Every Attack it performs ends in TurnEnd, which sends REQ_START_TURN and
            # judges only once that is answered. An ordinary attack reply comes out of
            # `end_turn`, which closes the turn, so that StartTurn is answered. This push
            # is the one Attack that does NOT pass through `end_turn`: the turn the
            # previous StartTurn opened was still marked open, the client's StartTurn was
            # dropped as a "repeat request", and nothing was ever sent again.
            #
            # Played on an emulator, 2026-12-16, tutorial on a fresh account, against the
            # published build of the commit that added this branch: Blink Slash killed
            # 103, the client sent 101 then 200, this branch answered the 200 with 104's
            # death, the client drew it and sent 101 -- "turn already open, ignoring
            # repeat request" -- and the watchdog logged BATTLE STALL 30s later with 105
            # at full HP. That commit's own replay recorded "the client sent StartTurn
            # and judged again"; this log shows a 101 arriving BEFORE the 200 as well,
            # and that one is what left the turn open.
            #
            # Read from the 2.2.7 binary afterwards, and it is unconditional:
            #   BattleStateMachine.OnAttack (0x17F90C4) -> SetPerformNext(8), Transit(6).
            #   PerformState.OnPerformEnd (0x196ABC8), nextKey 8 -> Transit(8), TurnEnd.
            #   TurnEndState.OnEnter (0x196E268) -> PanelBattle.DelayServerRPCStartTurn,
            #     whose MoveNext (0x16A5AC4) waits 0.15s and calls ServerRPCStartTurn.
            # ServerRPCJudge is only ever sent from OnPerformEnd with nextKey 4, which is
            # what HandleStartTurn (0x1689FB4) sets for intargs[0] != 1. So an Attack is
            # always followed by 101, never by 200. One cost of pushing a death as an
            # Attack, not addressed here: TurnEnd also runs UpdateStatusRound on
            # GetFirst(), so the acting unit's status counters tick once on the client
            # for a turn nobody took.
            #
            # So the turn is closed here, and the StartTurn that follows re-opens it.
            battle.turn_open = False
            return [battle_msg(bt.CMD_ATTACK, [], [j]) for j in held]
    msgs = _battle_replies(battle, cmd, intargs, strargs, state, uid)
    # ONE ATTACK PUSH PER REPLY, and the reason is in the client's state machine.
    #
    #   `PlayerBattle.HandleAttack` (0x16899EC) deserialises the payload into ONE shared
    #     field, `AttackData` at +0x20, overwriting it in place -- there is no queue --
    #     and then raises battle event 3 to play it.
    #   `BattleStateMachine.ChangeState` (0x17F83DC) is a no-op when the key it is given
    #     is the one it already holds: it logs "now CurrentKey is {0}!" and RETURNS,
    #     running neither OnLeave nor OnEnter.
    #   `PerformState.OnEnter` (0x196A9CC) is what ARMS and STARTS a perform -- it
    #     installs the OnPerformEnd delegate on the attack behaviour (+0x20) and kicks
    #     the animation. `OnLeave` (0x196AB20) clears that delegate again.
    #   `PerformState.OnPerformEnd` (0x196ABC8) is the ONLY exit from Perform: it calls
    #     ChangeState(nextKey), key 4 = SituationJudge, which is what makes the client
    #     send Judge(200).
    #
    # So a second Attack in the same reply is read in the same frame, overwrites
    # AttackData under the still-running first animation, and asks for Perform while
    # already in Perform. That transition is dropped, so the second attack is never
    # started -- and nothing is left to call OnPerformEnd. The client holds the second
    # payload with no run driving it, never leaves Perform, and never asks for anything
    # again. No exception, no skill bar, no enemy turn, server none the wiser.
    #
    # Watched on a phone and then reproduced on an emulator:
    # Lucifer's Blink Slash kills the tutorial's first mob, her passive The Supreme
    # (after_action, 180% ATK on the top-HP enemy) kills a second one inside `end_turn`,
    # and that out-of-band death went out as a second Attack right behind the first.
    # Reported as "she uses her first skill, it kills one enemy and then nothing
    # happens".
    #
    # So the queue is NOT drained onto a reply that already carries an attack. Nothing is
    # lost: the client finishes the animation and asks for a judge, and the drain below
    # puts the death on THAT reply, ahead of whatever else it carries -- the same
    # death-then-next-message order the wave-end branch already uses.
    if any(getattr(m, "cmd", None) in POPULATES_BATTLE_CMD for m in msgs):
        return msgs
    # ONE row, not the whole queue, for the same reason: each out-of-band death is its
    # own Attack push and the client performs them one at a time. The rest stay queued
    # and ride the following replies -- the client asks again after every animation, so
    # a backlog drains at one per round-trip rather than being dumped in a batch the
    # client would refuse all but the first of.
    pending = battle.dot_death_cmds_json(limit=1)
    if pending:
        log(f"    -> out-of-band death/tick flushed onto the cmd {cmd} reply "
            f"({len(battle._pending_dot_deaths)} more queued behind it)")
    return [battle_msg(bt.CMD_ATTACK, [], [j]) for j in pending] + msgs


def _log_client_disagreement(battle, cmd, strargs):
    """Say so in the log when the client's request contradicts the server's state.

    WE CANNOT ASK THE CLIENT WHAT IT BELIEVES -- but we do not have to, because some
    requests ARE an assertion of it. `ServerRPCAttack` names the attacker and the
    defender, so every tap tells us which unit the client thinks is acting and which
    one it thinks is still standing. If either contradicts us, the two pictures have
    already diverged, and the log can say so at the moment it becomes observable
    instead of after a player reports a frozen screen.

    Why this is the hinge. Most divergence is harmless -- an HP number a few points
    out, a stale icon -- and the next `sync` corrects it. Divergence about WHO ACTS is
    the kind that stalls the fight, because the client keeps its own ActionOrderList
    (BattleUnitManager.GetNextAction re-derives the queue from the Scv/SPD in `sync`)
    and will sit waiting on a unit the server has already moved past. Both checks below
    are about exactly that state.

    DETECT ONLY. Nothing is corrected here on purpose: a server that quietly rewrote
    the request would hide the very evidence this exists to produce, and which side is
    right is not always us. The attacker mismatch in particular is worth seeing raw --
    `_battle_replies` resolves the attack for the order the CLIENT named and then calls
    `end_turn()`, which rotates whoever the SERVER had acting, so on a mismatch one
    unit swings and a different one pays the gauge and the cooldowns.
    """
    if cmd != bt.REQ_ATTACK or not strargs:
        return
    acting = battle.acting_unit()
    attacker = strargs[0]
    defender = strargs[1] if len(strargs) > 1 else ""
    seen = getattr(battle, "_desync_seen", None)
    if seen is None:
        seen = battle._desync_seen = set()

    def once(key, msg):
        # One line per distinct disagreement per wave: a player re-tapping a dead
        # target would otherwise fill the log with the same fact.
        if (battle.wave, key) in seen:
            return
        seen.add((battle.wave, key))
        log(f"    !! DESYNC: {msg} (wave {battle.wave}, round {battle.round}). "
            f"Soft-lock signature.")

    if acting and attacker and attacker != acting.order:
        once(("actor", attacker, acting.order),
             f"client attacked with {attacker} while the server has {acting.order} "
             f"acting -- the two disagree about whose turn it is; the swing resolves "
             f"for {attacker} and end_turn() spends {acting.order}'s gauge")
    au = battle.units.get(attacker)
    if au is not None and not au.alive:
        once(("dead_attacker", attacker),
             f"client attacked with {attacker}, which the server has dead")
    du = battle.units.get(defender)
    # A dead ALLY is a legitimate target -- that is what a revive aims at -- so only an
    # opposing dead target is evidence. That is also the case that matters: a corpse the
    # client is still drawing on its feet is the shape every soft-lock here has taken.
    if du is not None and not du.alive and au is not None and du.team != au.team:
        once(("dead_target", defender),
             f"client attacked {defender}, which the server has dead at "
             f"{du.hp}/{du.max_hp} holding "
             f"{[getattr(s, 'name', '?') for s in du.statuses]} -- the client is still "
             f"drawing a unit the server has buried")


def _battle_replies(battle, cmd, intargs, strargs, state=None, uid=""):
    """The reply itself; see battle_replies for the death flush wrapped around it.

    The client drives the fight by asking; the server answers with the state it
    should render. Ready is sent by StartState.DoBattleStart once the scene is up
    (PlayerBattle.ServerRPCReady -> cmd 100, intargs=[auto flag]), and the fight
    only starts moving when we push the wave and then the first turn.
    """
    if cmd in (bt.REQ_READY, bt.REQ_START_TURN):
        # ReadyState.OnUpdate transits straight to TurnStart, which asks for 101 --
        # cmd 100 (Ready) is only sent on the auto-battle path -- so both mean "the
        # scene is up, give me something to do". The wave has to be opened first:
        # HandleWaveBegin is what runs SyncData and the wave-1 unit FX pass.
        if cmd == bt.REQ_READY and intargs:
            # **Ready's intargs[0] is the client's REMEMBERED auto-battle setting, and
            # ignoring it is why auto switched itself off every fight.**
            # `ServerRPCReady` (0x1687340) reads `ClientPrefs.GAME_SETTING.BattleAuto`
            # -- a client-side persisted preference, not per-battle state -- and sends
            # it here; it only forces 0 for PVP and BattleType 2/4, which is the game's
            # own rule that those modes may not auto. So the client remembers across
            # fights and TELLS us, and a fresh Battle defaulting to auto=False silently
            # overrode it: the player toggled auto on, the next battle's Ready said
            # `int=[1]`, we dropped it, and nothing auto-played until they toggled
            # again. Seen in the log as 501 int=[1] followed by 100 int=[1].
            #
            # Only REQ_READY carries this. REQ_START_TURN's intargs mean something
            # else entirely, so it must not touch `auto`.
            battle.auto = bool(intargs[0])
        if battle.turn_open:
            # TurnEnd re-asks while the previous answer is still being played out.
            # Answering again restarts the turn and makes the skill bar flicker.
            log("    (battle: turn already open, ignoring repeat request)")
            return []
        battle.turn_open = True
        msgs = []
        if not battle.wave_begun:
            battle.wave_begun = True
            msgs.append(battle_msg(bt.CMD_WAVE_BEGIN, [], [battle.battle_cmd_json()]))
        # intargs[0] picks the state AFTER the perform: 1 -> TurnEnd(8), anything
        # else -> SituationJudge(4). TurnEnd immediately asks for another turn, so
        # with an empty combo that spins. SituationJudge just idles until the server
        # judges, which is exactly the hand-off we want.
        msgs.append(battle_msg(bt.CMD_START_TURN, [0], [battle.battle_cmd_json()]))
        return msgs
    if cmd == bt.REQ_JUDGE and (battle.wave_cleared() or battle.party_wiped()):
        # The fight is decided, so answer the judge with the wave result instead of
        # another turn. intargs are [result, wave just fought, next AVG, end AVG,
        # start AVG]; the client sets BattleData.Wave from arg 1 and then increments
        # it itself in DoNextState, which either runs to the next wave (state 11,
        # which asks us for cmd 502) or finishes in GameWin.
        result = bt.WAVE_RESULT_WIN if battle.wave_cleared() else bt.WAVE_RESULT_LOSE
        # A WIPED party on a BOSS stage is reported as a WIN. Read that carefully: the
        # server still knows it lost -- `battle.wave_cleared()` is False, so
        # `battle_end_reward` pays no xp, no drops and no ratings -- this changes only
        # the number in the WaveEnd the CLIENT is told, because that number is what
        # decides whether the client finishes the fight or hangs.
        #
        # Decompiled, in order:
        #   `TurnEndState.OnWaveEnd` tests `IsBossStage()` -- the stage row's `_book`,
        #     8 on all 28 Guild Weekly stages -- BEFORE the battle type, and a boss
        #     stage routes to GameWinState either way, while a story stage routes to
        #     GameLoseState (which works: verified on the device).
        #   `GameWinState.ShowBattleResult` calls `ServerRPCBattleEnd`, which CLEARS
        #     `PlayerBattle+0xA0` (`CBNZ W20; STRB WZR,[X19,#0xA0]`) and only actually
        #     sends 505 when `BattleType == 0 && BattleResultType == 1`, i.e. on a win.
        #   `PanelBattleResult`'s `ShowResultPageInAnimation` coroutine parks on that
        #     same byte (`LDRB W8,[X0,#0xA0]; CBZ W8`) and never plays `_ResultTween`,
        #     so `PtRewardCb` never runs, so `isSkipEnabled` stays 0, and
        #     `OnClickNextStep` -- whose whole body is inside `if (isSkipEnabled)` --
        #     does nothing. The panel shows, the Record numbers fill in, and the tap is
        #     dead. Reported from a device three times.
        #
        # Nothing the server sends can restore that byte: `HandleEndReward` writes only
        # `+0x68`/`+0x70`, and `HandleWaveEnd` only `BattleResultType` at `+0xA8`. The
        # single lever we have is `BattleResultType`, and setting it to 1 makes the
        # client run its own 505 round-trip -- the path logged working on guild stages
        # 1000025 and 1000027 -- which settles, animates and releases the tap.
        #
        # The banner does not lie either way: "BATTLE ENDS!" is what a guild VICTORY
        # shows too, confirmed from the player's own footage. There is no victory
        # screen being faked here.
        if (result == bt.WAVE_RESULT_LOSE
                and (battle.stage or {}).get("_book") == BOSS_BOOK):
            log("    -> boss-stage wipe reported as WAVE_RESULT_WIN so the client "
                "runs its own battle-end; the server still scores it as a loss")
            result = bt.WAVE_RESULT_WIN
        # AVG ids: [2] is played by RushState during the run to the next room,
        # [3] after the battle, [4] is the next wave's pre-fight scene.
        next_avg = battle.avg(battle.interlude_avgs)
        end_avg = battle.avg(battle.after_avgs)
        start_avg = battle.avg(battle.before_avgs, battle.wave + 1)
        log(f"    -> wave {battle.wave}/{battle.wave_max} result {result} "
            f"avg next={next_avg} end={end_avg} start={start_avg}")
        # AN OUT-OF-BAND DEATH ON THE TURN THAT CLEARS A WAVE WAS BEING THROWN AWAY.
        #
        # `_pending_dot_deaths` was drained in exactly two places, both attack replies
        # (`play_turn_msgs` and REQ_ATTACK). A DoT tick, a counter or an after-action rule
        # that finishes the LAST enemy queues its death and then the next RPCs are judge ->
        # wave-end -> next-wave, none of which drained -- and `advance_wave` CLEARS the
        # queue. So the client was never told that unit died: no `die` row, no death
        # animation, its object left standing at full HP while the server had it dead.
        #
        # Reported from a device as exactly that: an AoE "supposed to kill 3 enemies
        # registered only two, third one had full hp", then the party "walk to wave 2 or 3
        # even tho someone survived. And it locks up."
        #
        # Sent BEFORE the wave-end message so the client plays the death and then ends the
        # wave, which is the order it would have got had the kill landed inside an attack.
        # ONE AT A TIME, AND THE WAVE END WAITS. Each death is its own Attack push and
        # the client can only perform one per reply (see battle_replies), so a reply
        # carrying two of them loses the second. Answering with just the death leaves
        # the client to animate it and ask again, and the wave ends on the ask that
        # finds the queue empty -- the client's own pacing, no backlog, and nothing
        # dropped by `advance_wave`.
        deaths = [battle_msg(bt.CMD_ATTACK, [], [j])
                  for j in battle.dot_death_cmds_json(limit=1)]
        if deaths:
            log(f"    -> out-of-band death flushed BEFORE the wave end "
                f"({len(battle._pending_dot_deaths)} more queued); the wave end waits "
                f"for the client to ask again")
            return deaths
        return [battle_msg(bt.CMD_WAVE_END,
                           [result, battle.wave, next_avg, end_avg, start_avg],
                           # BtCollector -- the per-unit damage table behind the
                           # results screen's Result button. An EMPTY dmgTbl ends the
                           # wave cleanly but leaves AllDamageList empty, and
                           # PanelBattleRecord indexes it unguarded, so the button
                           # threw ArgumentOutOfRange and appeared dead.
                           [battle.collector_json()])]
    if cmd == bt.REQ_NEXT_WAVE:
        # DESYNC TRIPWIRE, not a guard. The client decides when to walk to the next wave
        # (TurnEndState.DoNextState has already incremented its own BattleData.Wave by the
        # time it asks) and the server has always obeyed. That is fine while the two agree
        # about who is dead, and it is how a disagreement becomes PERMANENT when they do
        # not: the next wave spawns on top of a survivor the server still has standing.
        #
        # Reported from a device: an AoE "supposed to kill 3 enemies registered only two,
        # third one had full hp", then "they walk to wave 2 or 3 even tho someone survived.
        # And it locks up". The server cannot have reported that clear -- `wave_cleared()`
        # is `not team_alive(ENEMY)` -- so this ask is the first observable moment the two
        # disagree.
        #
        # NOT refused, deliberately: the client is waiting on CMD_NEXT_WAVE, and declining
        # would hang the fight here instead of later -- trading a diagnosable bug for an
        # undiagnosable one. Logged loudly instead, because 356 swept skill/hp combinations
        # could not reproduce the lost kill server-side.
        alive = [o for o, u in battle.units.items()
                 if u.team == bt.TEAM_ENEMY and u.alive]
        if alive:
            log(f"    !! DESYNC: client asked for wave {battle.wave + 1} while the server "
                f"still has {len(alive)} live enemy/enemies {alive} in wave "
                f"{battle.wave} -- hp {[battle.units[o].hp for o in alive]}. Advancing "
                f"anyway; the client believes they are dead. Soft-lock signature.")
        battle.advance_wave()
        log(f"    -> next wave {battle.wave}/{battle.wave_max}: "
            f"{[o for o, u in battle.units.items() if u.team == bt.TEAM_ENEMY]}")
        return [battle_msg(bt.CMD_NEXT_WAVE, [], battle.next_wave_strargs())]
    if cmd == bt.REQ_JUDGE:
        # PerformState.OnPerformEnd asks for the judge once the animation is done.
        # For a player unit, Judge (1200) transits to AttackState and shows the skill
        # bar; intargs are [action timeout, skill2 locked, skill3 locked, cd1..cd3]
        # and strargs[0] must equal PlayerGeneral.Uid or the handler silently no-ops.
        # For an enemy unit there is nobody to ask, so the server plays its move.
        if battle.player_turn():
            if not battle.auto:
                return [battle_msg(bt.CMD_JUDGE, battle.judge_args(), [uid])]
            # Auto-battle: the skill bar is hidden, so nobody can tap and the client
            # will sit in SituationJudge forever waiting on us. Send the Judge (the
            # panel still refreshes off it) and then immediately play the move.
            msgs = [battle_msg(bt.CMD_JUDGE, battle.judge_args(), [uid])]
            return msgs + play_turn_msgs(battle, bt.TEAM_ENEMY)
        return play_turn_msgs(battle, bt.TEAM_PLAYER)
    if cmd == bt.REQ_ATTACK:
        # PlayerBattle.ServerRPCAttack: intargs [skillKey, skillClass],
        # strargs [attacker order, defender order].
        attacker = strargs[0] if strargs else ""
        defender = strargs[1] if len(strargs) > 1 else ""
        # skillKey is the 1-based button slot (AttackState maps it to
        # CharData.SkillList[key-1]), not a skill id -- resolve it against the same
        # skill list we published in BattleDatas.
        skill_key = intargs[0] if intargs else 1
        unit = battle.units.get(attacker)
        skills = unit.skills if unit else []
        # A locked slot (on cooldown, gauge short, or ability_seal) is normally caught
        # by the disabled button client-side; re-check server-side so a raw/replayed
        # request can't bypass a seal.
        asked = skill_key
        if unit and (skill_key - 1) not in battle.usable_slots(unit):
            skill_key = 1
        skill = skills[skill_key - 1] if 0 < skill_key <= len(skills) else 0
        # Say when the slot was downgraded. It used to log the slot it FELL BACK to, so
        # a player who tapped skill 3 and got a basic attack was indistinguishable in
        # the log from one who tapped skill 1 -- and the fallback is silent client-side
        # too, so nothing anywhere recorded that the tap did not do what it looked like.
        log(f"    -> attack {attacker} -> {defender} "
            f"(slot {skill_key} = skill {skill})"
            + (f" [asked slot {asked}, not usable]" if asked != skill_key else ""))
        battle.spend_skill(attacker, skill_key - 1)
        body = battle_msg(bt.CMD_ATTACK, [],
                          [battle.attack_cmd_json(attacker, defender, skill)])
        battle.end_turn()
        # The kill an after-action passive or a start-of-turn DoT makes inside
        # `end_turn` lands after this payload was built. It stays queued and rides the
        # client's NEXT ask -- one attack per reply, see battle_replies.
        return [body]
    if cmd == bt.REQ_RETREAT:
        # Menu -> Retreat. `HandleRetreat` deserialises strargs[0] into a BtCollector,
        # sets BattleResultType = 2 (the loss/abandon value) and dispatches BattleEvent 4,
        # which is what actually tears the battle down. strargs must have >= 1 entry.
        # BtCollector's only [JsonProperty] is `type`; everything else arrives through its
        # ctor param `dmgTbl`, so send that explicitly rather than letting it come in null.
        log(f"    -> retreat (stage {battle.stage_id}, turn {battle.round})")
        return [battle_msg(bt.CMD_RETREAT, [],
                           [json.dumps({"type": 0, "dmgTbl": []},
                                       separators=(",", ":"))])]
    if cmd == bt.REQ_BATTLE_END:
        # Sent by GameWinState.ShowBattleResult once the victory cinematic ends; the
        # results panel then wants PlayerBattle.RewardData, which arrives on the
        # PlayerStage channel rather than the battle one.
        log(f"    -> battle end (stage {battle.stage_id}, "
            f"{'win' if battle.wave_cleared() else 'loss'})")
        return battle_end_reward(battle, state) if state else []
    if cmd == bt.REQ_AUTO:
        # ServerRPCSetAuto(set) -> intargs=[set], no strargs. HandleAutoSet
        # (0x1688FEC) does NOTHING unless strargs[0] equals PlayerGeneral.Uid
        # (+0x28) -- the whole body is inside that string comparison -- so the reply
        # must name the player. It then sets GameSetting.BattleAuto and fires
        # BattleEvent 6.
        want = intargs[0] if intargs else 0
        battle.auto = bool(want)
        log(f"    -> auto-battle {'on' if want else 'off'}")
        msgs = [battle_msg(bt.CMD_AUTO_SET, [want], [uid])]
        # Turning auto ON mid-turn: the client has already hidden the skill bar and is
        # idling in SituationJudge, so nothing will ask us for anything again. Kick the
        # turn here or the fight deadlocks until auto is switched back off.
        if battle.auto and battle.turn_open and battle.player_turn():
            msgs += play_turn_msgs(battle, bt.TEAM_ENEMY)
            log("    -> auto kick (turn was already open)")
        return msgs
    if cmd == bt.REQ_CHAR_INFO:
        # ServerRPCCharInfo(order) -> strargs=[order]. The in-battle unit-detail
        # popup. HandleCharCurInfoCmd (0x168A6C0) deserializes strargs[0] as
        # **BattleCharData** -- a different class from the LightBattleChar in
        # BattleDatas -- and raises BattleEvent 7. A parse failure just logs, so a
        # bad shape is silent; check the popup actually fills in.
        order = strargs[0] if strargs else ""
        unit = battle.units.get(order)
        if not unit:
            log(f"    (battle: char info for unknown order {order!r})")
            return []
        log(f"    -> char info for order {order} (char {unit.char_id})")
        return [battle_msg(bt.CMD_CHAR_INFO, [],
                           [json.dumps(unit.battle_char_data(uid),
                                       separators=(",", ":"))])]
    if cmd == bt.REQ_CHANGE_CHAR:
        # ServerRPCChangeChar(order) -> strargs=[order of the BACKUP coming in].
        # HandleChangeCharCmd (0x168AE34) reads strargs[0]=incoming,
        # strargs[1]=outgoing and, only when there are 3+, strargs[2] as a
        # List<string> that replaces BattleData.CharListByScv AND ActionOrderList.
        # It swaps the two units' order fields and tweens their positions.
        incoming = strargs[0] if strargs else ""
        acting = battle.acting_unit()
        outgoing = acting.order if acting else ""
        if not battle.swap_units(incoming, outgoing):
            log(f"    (battle: change char rejected, {incoming!r} not on the field)")
            return []
        log(f"    -> change char {outgoing} <-> {incoming}")
        return [battle_msg(bt.CMD_CHANGE_CHAR, [],
                           [incoming, outgoing,
                            json.dumps(battle.action_order(),
                                       separators=(",", ":"))])]
    if cmd == bt.REQ_SELECT_RUNE:
        # ServerRPCRuneSelect(idx) -> intargs=[idx], the candidate the player kept.
        # **Reply 1508 carries [itemID, itemCount], NOT the index.** HandleSelectRune
        # (0x168A5A8) re-raises the intargs as BattleEvent 12, and the listener is
        # PanelBattleRuneResult.OnBattleEnd (0x16BAB78), which returns early unless the
        # list has >= 1 entry and then reads [0] as ItemID and [1] as ItemCount for its
        # reward icon -- and only after that does it reach UpdateResultState(7), the
        # call that ends the sequence. Echoing the index alone leaves it hanging.
        pick = intargs[0] if intargs else 0
        held = (state or {}).get("_rune_pick") or {}
        cands = held.get("cands") or []
        if not cands:
            # **508 ARRIVES TWICE.** The panel's countdown auto-fires
            # ServerRPCRuneSelect on expiry (GetRuneTimer's MoveNext, 0x16BB658), so a
            # manual Claim followed by the timer running out sends it a second time.
            # Answering [0, 0] made the panel render item id 0. Replay the same grant
            # instead -- idempotent, and it keeps the reply honest.
            last = (state or {}).get("_rune_last")
            if not last:
                log(f"    -> rune select {pick}: nothing held, ignoring")
                return []
            log(f"    -> rune select {pick}: repeat, re-answering item {last[0]}")
            return [battle_msg(bt.CMD_SELECT_RUNE, [int(last[0]), int(last[1])], [])]
        entry = cands[pick] if 0 <= pick < len(cands) else cands[0]
        ps.store_rune(state, entry)
        state.pop("_rune_pick", None)
        state["_rune_last"] = [int(entry["iid"]), 1]
        ps.save(state)
        log(f"    -> starshard kept: item {entry['iid']} uid {entry['uid']} "
            f"(of {len(cands)} offered)")
        # **The storage sync alone leaves the COUNT stale.** Cmd 84-87 carries the item
        # list and raises BackpackEvent 4; the "Inventory n/999" figure comes from the
        # backpack INFO rows, which only cmd 83 and BACKPACK_CHANGE carry. Pushing just
        # the list showed the new shard in the grid while the counter still read the
        # login value -- 3 icons over "2/999". BACKPACK_CHANGE sends both, and raises
        # event 1, the one an already-open panel refreshes on.
        return [battle_msg(bt.CMD_SELECT_RUNE, [int(entry["iid"]), 1], []),
                backpack_msg(BACKPACK_CHANGE, [0],
                             [ps.backpacks_all_json(state,
                                                    {ps.BP_STORAGE_EQUIPMENT}),
                              ps.backpack_info_json(state)])]
    if cmd == bt.REQ_RECONNECT:
        # Same cmd for BOTH buttons on the "rejoin your battle?" prompt --
        # CB_Reconnect sends intargs=[1] on accept, CB_ReconnectCancel sends [0] on
        # decline. Accept: replay the same BattleDatas handoff the fight started with
        # (we hold the live Battle -- reconstructed at login if this is a fresh
        # process, see handle()'s LOGIN branch). Decline: send nothing back (forcing
        # the player into a battle they just said no to would be worse than the
        # prompt itself) -- the caller drops the saved snapshot for a decline the
        # same way it does for an explicit retreat, so the prompt does not nag again
        # on the next login.
        accept = bool(intargs) and intargs[0] == 1
        if not accept:
            log(f"    -> reconnect DECLINED (stage {battle.stage_id}) -- dropping "
                "the saved battle")
            return []
        log(f"    -> reconnect to stage {battle.stage_id}, wave "
            f"{battle.wave}/{battle.wave_max}")
        battle.turn_open = False
        return [start_battle_msg(battle)]
    if cmd in (bt.REQ_REPLAY, bt.REQ_REPLAY_LAST):
        # We keep no battle records, and HandleReplayBattleRecord (0x168B378) has a
        # first-class way to say so: intargs=[chunk, total] with the assembled
        # strargs equal to the sentinel makes it clear the buffer and show
        # ConfirmMsg 33 instead of entering ReplayMode on empty data.
        log("    -> replay unavailable (no records kept)")
        return [battle_msg(bt.CMD_REPLAY_RECORD, [1, 1], [bt.REPLAY_NONE])]
    if cmd == bt.REQ_REPORT_ERROR:
        # ServerRPCReportError(errSkillID) -> intargs=[skill id],
        # strargs=[tempReply]. Pure diagnostics: there is no ReportError in
        # BattleRpcClientCmd, so the client neither expects nor waits for anything.
        skill = intargs[0] if intargs else 0
        log(f"    (ack Battle.ReportError, skill {skill} -- no reply cmd exists)")
        return []
    log(f"    (battle: no handler for cmd {cmd})")
    return []


def heartbeat_reply(req_id):
    """PlayerSessionClientCmd cmd=17. HandleHeartbeatReply requires intargs of size
    3 or 4 ([server_unix_time, boot_time, reset_day_time], optional 4th==1 forces a
    battle-match check) and `id` must be the id from the client's request -- it is
    looked up via AsyncOpManager.TryGetManagedAsyncOp, and an unknown id is dropped
    silently, which is what "Heartbeat timeout" actually means.
    """
    return rpc_pack(make_rpc(PLAYER_SESSION,
                             uint32s=[[SESSION_HEARTBEAT_REPLY],
                                      [int(time.time()), BOOT_TIME, RESET_DAY_TIME]],
                             uint64s=[[req_id]],
                             strings=[[]]))


# ---- connection ----------------------------------------------------------

# ---- the RPC handler registry ---------------------------------------------------
#
# Dispatch as DATA rather than as a 78-branch `elif index == X and cmd == Y` chain.
#
# Not a style preference. tools/rpc_coverage.py has to PARSE THE SOURCE of handle() to
# learn what is answered: it regexes for `index == A ... cmd == B`, grew a second regex
# for `cmd in (A, B)` after Backpack and Mail under-reported for a release, and still
# produced a wrong number for Battle because its answers arrive through two paths the
# scan cannot see (docs/rpc_coverage.md records all of this). Every one of those is a
# symptom of the table being control flow. With the registry, coverage is exactly
# `set(client_cmds) - set(HANDLERS)`.
#
# MIGRATED ONE SUBSYSTEM AT A TIME, and now complete: every (index, cmd) pair the
# server answers is in this table except Battle, which stays in battle_replies() -- a
# dispatcher of its own, gated on a live fight, and keyed on more than (index, cmd).
# Login is not an RPC at all (MSG_LOGIN) and REBINDS `state`, so it stays in handle().
# A registered pair is looked up FIRST; the chain below it holds only Battle, the
# sync-reply table and FIRE_AND_FORGET. tools/lift_rpc_handlers.py is how the branches
# got here, and test_rpc_registry.py drives one frame per subsystem through a socket.
HANDLERS = {}


class Conn:
    """Per-connection state a handler may CHANGE, as opposed to read.

    `battle` is the live fight, or None. It used to be a local of handle() named
    `cur_battle`, which meant the two branches that start a fight -- Stage execute and
    the Guild Weekly -- could never leave the chain: a function cannot rebind a caller's
    local. Kept off `session` deliberately: that dict is published to disk as JSON for
    the save editor's is-anyone-playing check, and a Battle object would break the
    publish silently (it is wrapped in a bare except).
    """
    __slots__ = ("battle", "battle_seen", "battle_sent", "battle_stalled")

    def __init__(self):
        self.battle = None
        # --- battle stall watchdog, see check_battle_stall -------------------------
        self.battle_seen = None       # time.time() of the last battle RPC from the client
        self.battle_sent = ()         # the cmds of the last battle reply we sent
        self.battle_stalled = False   # already warned about the current silence


class Rpc:
    """One request, as a registered handler sees it. `send` is the connection's."""
    __slots__ = ("state", "session", "cx", "send", "index", "cmd", "rid",
                 "intargs", "strargs", "strargs2")

    def __init__(self, state, session, cx, send, index, cmd, rid, intargs, strargs,
                 strargs2):
        self.state, self.session, self.cx, self.send = state, session, cx, send
        self.index, self.cmd, self.rid = index, cmd, rid
        self.intargs, self.strargs, self.strargs2 = intargs, strargs, strargs2


def rpc(index, *cmds):
    """Register fn for every (index, cmd) named. One function may answer several."""
    def deco(fn):
        for cmd in cmds:
            if (index, cmd) in HANDLERS:
                raise RuntimeError(f"duplicate handler for index={index:#x} cmd={cmd}")
            HANDLERS[(index, cmd)] = fn
        return fn
    return deco


# ---- Mail ------------------------------------------------------------------------

@rpc(PLAYER_MAIL_SERVER, MAIL_REQ_LIST_PANEL)
def mail_list(r):
    # The Mail panel's own list request. Echo `rid` -- it waits on an AsyncOp keyed by
    # it, and SetMailList also buffers the chunks under that id, finalising only when
    # dataEnd (intargs[1]) is 1.
    log(f"    -> mail list reply ({len(r.state.get('mail', []))} mails, "
        f"{ps.unread_mail_count(r.state)} unread, id {r.rid})")
    r.send(MSG_RPC, uint64_msg(PLAYER_MAIL, MAIL_RPLY_LIST, [0, 1],
                               [ps.mail_list_json(r.state)], req_id=r.rid))
    r.send(MSG_RPC, uint64_msg(PLAYER_MAIL, MAIL_RPLY_UNREAD,
                               [0, ps.unread_mail_count(r.state), 0], [], req_id=r.rid))


@rpc(PLAYER_MAIL_SERVER, MAIL_REQ_RECEIVE, MAIL_REQ_RECEIVE_ALL)
def mail_receive(r):
    # cmd 5 claims one mail (uid in strargs[0]), cmd 7 claims every unread one. The
    # reply is cmd 8 whose strargs[0] is the JSON list of uids actually claimed --
    # ReceiveAllAttachments marks exactly those read and pops the item display for them.
    want = r.strargs if r.cmd == MAIL_REQ_RECEIVE and r.strargs else None
    claimed, buckets = ps.claim_mail(r.state, want)
    ps.save(r.state)
    log(f"    -> mail receive {claimed} (buckets {sorted(buckets)})")
    r.send(MSG_RPC, uint64_msg(PLAYER_MAIL, MAIL_RPLY_RECEIVE, [0],
                               [json.dumps(claimed, separators=(",", ":"))], req_id=r.rid))
    # the popup is display only -- push whatever the grant touched
    if "char" in buckets:
        # A cast, a Bunrei or a skill book lands in the ROSTER now (grant_reward
        # routes `_action 1` there); the Cast List only refetches on login, so
        # without this push the reward popup plays and nothing appears.
        r.send(MSG_RPC, uint_msg(0x771EA36E, 528, [1, 1], [ps.char_json(r.state)]))
    if "backpack" in buckets:
        r.send(MSG_RPC, backpack_msg(84, [1],
                                     [ps.backpack_json(r.state, ps.BP_STORAGE_NORMAL)]))
    if "currency" in buckets:
        r.send(MSG_RPC, sint_msg(0xBC8FDA7C, 512, [], [ps.currency_json(r.state)]))
    if "energy" in buckets:
        r.send(MSG_RPC, uint_msg(0xAE487D79, 512, [], [ps.energy_json(r.state)]))


# ---- Guild -----------------------------------------------------------------------

def _guild_error(r, errno):
    r.send(MSG_RPC, uint_msg(GUILD_CLIENT, GUILD_RPLY_ERROR, [errno], []))


@rpc(GUILD_SERVER, GUILD_REQ_CREATE)
def guild_create(r):
    # RequestServerCreateGuild: intargs = [badge, joinFree], strargs = [name, ad]. It
    # opens PanelLoadingWaiting(1) before sending, so this MUST be answered either way.
    # The reply (529) carries the whole GuildInfo in strargs[0] and sets gStatus = 1
    # itself; there are no intargs.
    badge = r.intargs[0] if r.intargs else 0
    join_free = r.intargs[1] if len(r.intargs) > 1 else 0
    gname = r.strargs[0] if r.strargs else ""
    gad = r.strargs[1] if len(r.strargs) > 1 else ""
    ok, errno = ps.create_guild(r.state, gname, gad, badge, join_free)
    if not ok:
        log(f"    -> guild create REFUSED ({gname!r}): errno {errno}")
        _guild_error(r, errno)
        return
    ps.save(r.state)
    log(f"    -> guild created: {gname!r} badge {badge} (-{ps.GUILD_CREATE_MIRA} Mira)")
    r.send(MSG_RPC, uint_msg(GUILD_CLIENT, GUILD_RPLY_CREATE, [], [ps.guild_json(r.state)]))
    # 200,000 Mira just left the account; the header balance is cached from the login
    # sync and nothing on this path refreshes it.
    r.send(MSG_RPC, sint_msg(0xBC8FDA7C, 512, [], [ps.currency_json(r.state)]))


@rpc(GUILD_SERVER, GUILD_REQ_QUIT, GUILD_REQ_DISBAND)
def guild_quit(r):
    # Both clear MyGuild and drop gStatus to 0 client-side. quit (534) reads nothing;
    # disband (535) logs strargs[0], so it needs the guild uid it is about to forget.
    guid = (r.state.get("guild") or {}).get("uid", "")
    ok, errno = ps.quit_guild(r.state)
    if not ok:
        log(f"    -> guild quit/disband REFUSED: errno {errno}")
        _guild_error(r, errno)
    elif r.cmd == GUILD_REQ_QUIT:
        ps.save(r.state)
        log("    -> left the guild")
        r.send(MSG_RPC, uint_msg(GUILD_CLIENT, GUILD_RPLY_QUIT, [], []))
    else:
        ps.save(r.state)
        log(f"    -> guild {guid} disbanded")
        r.send(MSG_RPC, uint_msg(GUILD_CLIENT, GUILD_RPLY_DISBAND, [], [guid]))


@rpc(GUILD_SERVER, GUILD_REQ_MEMBER_LIST)
def guild_members(r):
    # 562: intargs[0] becomes MyGuild.MembersTimestamp, strargs[0] is a MembersInfo.
    # Fired from PanelGuild.OnEnterGuild and from OnReconnected on BOTH guild panels.
    r.send(MSG_RPC, uint_msg(GUILD_CLIENT, GUILD_RPLY_MEMBERS, [int(time.time())],
                             [ps.guild_members_json(r.state)]))


@rpc(GUILD_SERVER, GUILD_REQ_SIGN)
def guild_sign(r):
    # The daily guild check-in, sent from PanelGuild.onActive on every open with
    # intargs=[signSum[0]]. 577 replaces signSum wholesale with our intargs (event
    # INFO_UPDATE, which is what redraws the progress bar); 567 is a flat [id, count,
    # ...] pair list behind the "you received" popup, so it only goes out when a tier
    # was actually crossed.
    total, earned = ps.guild_sign(r.state)
    ps.save(r.state)
    log(f"    -> guild sign-in: {total} today" + (f", rewards {earned}" if earned else ""))
    r.send(MSG_RPC, uint_msg(GUILD_CLIENT, GUILD_RPLY_SIGN, [total], []))
    if earned:
        flat = [v for pair in earned for v in pair]
        r.send(MSG_RPC, uint_msg(GUILD_CLIENT, GUILD_RPLY_SIGN_REWARD, flat, []))
        # Guild Pt is a CURRENCY (item 4 -> type 64), and the balance is cached from the
        # login sync -- the reward popup does not update it. Push the currency or the
        # points are real on disk and invisible in the shop.
        r.send(MSG_RPC, sint_msg(0xBC8FDA7C, 512, [], [ps.currency_json(r.state)]))


@rpc(GUILD_SERVER, GUILD_REQ_SETTING)
def guild_setting(r):
    # intargs = [badge, joinFree]; the reply echoes them straight into MyGuild (event
    # SETTING_INT).
    badge = r.intargs[0] if r.intargs else 0
    join_free = r.intargs[1] if len(r.intargs) > 1 else 0
    ok, errno = ps.guild_set_setting(r.state, badge, join_free)
    if not ok:
        _guild_error(r, errno)
        return
    ps.save(r.state)
    log(f"    -> guild setting: badge {badge}, joinFree {join_free}")
    r.send(MSG_RPC, uint_msg(GUILD_CLIENT, GUILD_RPLY_SETTING, [badge, join_free], []))


@rpc(GUILD_SERVER, GUILD_REQ_EDIT)
def guild_edit(r):
    # receivedEdit switches on intargs[0] (EditType):
    #   2 AD       -> strargs[0]
    #   3 ANNOUNCE -> strargs[0] plus intargs[1] = editTime
    #   1 OWNER    -> strargs = [ownerUID, ownerName]
    # It also returns early unless gStatus == 1, so an edit that arrives while not in a
    # guild is silently dropped client-side.
    etype = r.intargs[0] if r.intargs else 0
    ok, errno = ps.guild_edit(r.state, etype, r.strargs)
    if not ok:
        log(f"    -> guild edit type {etype} REFUSED: errno {errno}")
        _guild_error(r, errno)
        return
    ps.save(r.state)
    g = r.state["guild"]
    log(f"    -> guild edit type {etype}")
    r.send(MSG_RPC, uint_msg(GUILD_CLIENT, GUILD_RPLY_EDIT, [etype, int(g["edit_time"])],
                             [r.strargs[0] if r.strargs else ""]))


@rpc(GUILD_SERVER, GUILD_REQ_CARD_INFO)
def guild_card(r):
    # The guild name-card popup (PanelNameCard.OnGuildCard). strargs[0] is a
    # GuildCardInfo; a parse failure just returns, leaving the popup blank, so the keys
    # matter.
    r.send(MSG_RPC, uint_msg(GUILD_CLIENT, GUILD_RPLY_CARD_INFO, [],
                             [ps.guild_card_json(r.state)]))


@rpc(GUILD_SERVER, GUILD_REQ_RECOMMEND, GUILD_REQ_SEARCH)
def guild_browse(r):
    # Browsing other people's guilds. strargs[0] is a JSON ARRAY of GuildListItem and an
    # empty one is a clean no-op: the list is cleared, deserialized, and the
    # REMOMMEND_LIST/SEARCH_LIST event fires with nothing in it. There are no other
    # guilds, so empty is correct rather than merely safe.
    reply = GUILD_RPLY_RECOMMEND if r.cmd == GUILD_REQ_RECOMMEND else GUILD_RPLY_SEARCH
    r.send(MSG_RPC, uint_msg(GUILD_CLIENT, reply, [], ["[]"]))


@rpc(GUILD_SERVER, GUILD_REQ_APPLY, GUILD_REQ_APPLY_CANCEL, GUILD_REQ_CHECK,
     GUILD_REQ_KICK, GUILD_REQ_SET_RANK)
def guild_needs_another_player(r):
    # Every one of these needs a second player to exist. Answer as an error rather than
    # not at all: cmd 65535 is the only branch that closes PanelLoadingWaiting, which
    # apply in particular opens before sending.
    log(f"    -> guild cmd {r.cmd} needs another player; replying errno {ps.ERR_GUILD_OTHER}")
    _guild_error(r, ps.ERR_GUILD_OTHER)


# ---- Char ------------------------------------------------------------------------------
@rpc(PLAYER_CHAR_SERVER, CHAR_REQ_FORMATION)
def char_formation(r):
    # intargs = [teamIndex + 1, support, 1]; strargs = the slot
    # uids. Persist it and echo the stored FormationData back --
    # the client does not apply its own edit until this lands.
    team_no = r.intargs[0] if r.intargs else 1
    support = r.intargs[1] if len(r.intargs) > 1 else 0
    data = ps.set_formation(r.state, team_no - 1, r.strargs, support)
    log(f"    -> formation {team_no} set to {data['array']} "
        f"(support {support})")
    r.send(MSG_RPC, uint_msg(
        PLAYER_CHAR, CHAR_RPLY_FORMATION, [team_no, 0],
        [json.dumps(data, separators=(",", ":"))]))


@rpc(PLAYER_CHAR_SERVER, CHAR_REQ_SYNC_ID_DATA)
def char_sync_id_data(r):
    # The Soulpedia ("Cast -> Soulpedia", PanelCharacterList in
    # illustration mode). OnEnterIllustrationCharacterList calls
    # PlayerChar.RequestCharIDData() -> cmd 310, and the grid does
    # not draw until the reply lands: receivedSyncIDData is what
    # dispatches CharEvent 21, the event the panel repopulates on.
    # Unanswered, the panel opens as an empty black page with only
    # its frame -- no grid, no tabs, no completion label.
    #
    # Reply is cmd 567 with intargs [bookRank, bookSumXp,
    # bookLeftXp] -- all three are indexed unconditionally, so a
    # short list throws -- and strargs[0] = charIDDic. strargs may
    # be empty (the handler skips the deserialize and still fires
    # the event), but then the pedia cannot mark anything owned.
    rank, sum_xp, left_xp = ps.book_progress(r.state)
    id_tbl = ps.char_id_table(r.state)
    log(f"    -> charIDData sync ({len(id_tbl)} owned, "
        f"book rank {rank})")
    r.send(MSG_RPC, uint_msg(
        PLAYER_CHAR, CHAR_RPLY_SYNC_ID_DATA,
        [rank, sum_xp, left_xp],
        [json.dumps(id_tbl, separators=(",", ":"))]))


@rpc(PLAYER_CHAR_SERVER, CHAR_REQ_GIFT)
def char_gift(r):
    # Consonance -> Send Gifts. intargs =
    # [charID, itemId, amount, itemId, amount, ...], no strargs.
    # Identified by CHAR ID, not roster uid.
    #
    # giftReply reads ONLY intargs[0] and feeds it straight into
    # UICharacterRoom._lbAddKizunaExpNum -- so that value is the
    # KARMA XP GAINED (the floating "+N"), not the char id. It
    # refreshes nothing else, which is why the karma rank on the
    # surrounding page stays stale until the panel is reopened.
    #
    # The actual state has to be pushed separately with
    # update_friendly (552): strargs[0] = {"<charId>": [flv, fxp]},
    # which receivedUpdateFriendly writes into charIDDic (arr[0] ->
    # friendlyLevel, arr[1] -> friendlyXp) and flags as updated.
    # Send the data BEFORE the reply so the "+N" tween lands on
    # already-current numbers.
    char_id = r.intargs[0] if r.intargs else 0
    pairs = list(zip(r.intargs[1::2], r.intargs[2::2]))
    ok, karma_xp, used, rank_paid = ps.give_gifts(
        r.state, char_id, pairs)
    if ok:
        ps.save(r.state)
        k = ps.karma_of(r.state, char_id)
        log(f"    -> gifts to char {char_id}: {used} = +{karma_xp} "
            f"karma -> rank {k['flv']} ({k['fxp']} xp)"
            + (f", rank bonuses {rank_paid}" if rank_paid else ""))
        r.send(MSG_RPC, uint_msg(
            PLAYER_CHAR, CHAR_RPLY_UPDATE_FRIENDLY, [],
            [json.dumps({str(char_id): [k["flv"], k["fxp"]]},
                        separators=(",", ":"))]))
        r.send(MSG_RPC, backpack_msg(
            84, [1],
            [ps.backpack_json(r.state, ps.BP_STORAGE_NORMAL)]))
        # Gifts can cross several Karma ranks in one feed, and each
        # crossed rank pays its Rank Bonus row.
        #
        # Pass the REAL karma dict, not a synthetic {"_paid": ...}.
        # `grant_karma` stashes `_rows` on it too -- the char_flv row
        # ids the RANK UP splash is built from -- and a hand-made
        # dict silently drops them, so the 563s never went out and
        # PanelEvilUp closed on an empty queue. `karma_of` returns
        # that same dict, which is why `k` already has both.
        if rank_paid or k.get("_rows"):
            for _b in karma_reward_msgs(r.state, k):
                r.send(MSG_RPC, _b)
        # cmd 84 updates the bag data but dispatches BackpackEvent
        # 4, which no open panel listens to. Only cmd 145
        # (HandleBackpackChagne) dispatches BackpackEvent 1, which
        # is what UICharacterRoom.OnCharGiftUpdate subscribes to --
        # so this is what makes an already-open gift list redraw
        # instead of correcting itself on reopen.
        # cmd 145 (HandleBackpackChagne) is PARKED, not solved.
        # It is the only command that dispatches BackpackEvent 1,
        # the event an open panel refreshes on, so it is what would
        # make gift counts tick down live rather than on reopen.
        # It currently throws. What is established:
        #
        #   145 off             -> 0 NREs / 2 gifts
        #   145 on, real data   -> 1 NRE  / 1 gift
        #   145 on, EMPTY data  -> 2 NREs / 2 gifts   (payload is
        #                          NOT the trigger)
        #   145 on, at LOGIN with no panel open -> still throws
        #                       => an always-on subscriber, not a
        #                          character-room panel
        #
        # Ruled out: PlayerBackpack's ctor allocates _storageList
        # and _backpackInfo, so UIItemConsole.OnBackpackUpdate's
        # two dictionary derefs are not the null. BackpackEvent 1
        # has ~20 subscribers (xrefs to
        # Method$EventDispatcher_BackpackEvent_.AddListener) and
        # the catch in TitanStack.StackCore.poll logs only
        # e.Message, so the stack is lost. Frida cannot attach
        # (the emulator's ARM translation layer breaks it), so the
        # remaining approach is to enumerate the subscribers that
        # are live at login and check each handler's derefs against
        # what we sync.
        #
        # Left OFF: it throws AND does not refresh, so it buys
        # nothing over the stale-until-reopen behaviour. Counts are
        # correct -- cmd 84 above updates the data, it just
        # dispatches BackpackEvent 4, which no open panel observes.
    else:
        log(f"    -> gift REFUSED for char {char_id} "
            f"(pairs={pairs}) -- not held, or not a gift item")
    r.send(MSG_RPC, uint_msg(PLAYER_CHAR, CHAR_RPLY_GIFT,
                           [karma_xp], []))


@rpc(PLAYER_CHAR_SERVER, CHAR_REQ_KIZUNA_SET)
def char_kizuna_set(r):
    # Soul Book Kizuna, equip. intargs = [charID, ...rowIds]; the
    # reply mirrors it, and receivedBookKizunaSet rebuilds the list
    # from those ids while reading each level out of the
    # BookKizunaLvData it already holds from the char sync.
    cid = r.intargs[0] if r.intargs else 0
    rows = list(r.intargs[1:]) if len(r.intargs) > 1 else []
    ok, stored = ps.set_kizuna(r.state, cid, rows)
    if ok:
        ps.save(r.state)
        log(f"    -> kizuna set char {cid} -> {stored}")
    else:
        log(f"    -> kizuna set REFUSED char {cid} rows={rows} "
            f"-- more than {ps.MAX_KIZUNA_EQUIP} equipped")
    r.send(MSG_RPC, uint_msg(PLAYER_CHAR, CHAR_RPLY_KIZUNA_SET,
                           [cid] + stored, []))


@rpc(PLAYER_CHAR_SERVER, CHAR_REQ_KIZUNA_LVUP)
def char_kizuna_lvup(r):
    # Soul Book Kizuna, level up. intargs = [charID, rowID, nowLv]
    # in and [charID, rowID, NEW level] back.
    cid = r.intargs[0] if r.intargs else 0
    row = r.intargs[1] if len(r.intargs) > 1 else 0
    now = r.intargs[2] if len(r.intargs) > 2 else 0
    ok, lv = ps.kizuna_level_up(r.state, cid, row, now)
    if ok:
        ps.save(r.state)
        log(f"    -> kizuna lvup char {cid} row {row}: "
            f"{now} -> {lv}")
    else:
        log(f"    -> kizuna lvup REFUSED char {cid} row {row} "
            f"-- client says lv {now}, we have {lv}")
    r.send(MSG_RPC, uint_msg(PLAYER_CHAR, CHAR_RPLY_KIZUNA_LVUP,
                           [cid, row, lv], []))


@rpc(PLAYER_CHAR_SERVER, CHAR_REQ_LIMIT_IMPART)
def char_limit_impart(r):
    # Inherit. intargs = [costType] (1 = Inherit Gem, 2 = diamonds),
    # strargs = [apprentice uid, mentor uid]. Reply 544 has its own
    # handler, receivedLimitImpart, which writes exactly three ints:
    # apprentice.limit_book, mentor.limit_book, mentor.limit_char.
    in_uid = r.strargs[0] if r.strargs else ""
    out_uid = r.strargs[1] if len(r.strargs) > 1 else ""
    ctype = r.intargs[0] if r.intargs else ps.INHERIT_COST_ITEM
    ok, a_book, m_book, m_char, why = \
        ps.inherit_char(r.state, in_uid, out_uid, ctype)
    if ok:
        ps.save(r.state)
        log(f"    -> inherit {out_uid} -> {in_uid} "
            f"(costType {ctype}; apprentice book {a_book}, "
            f"mentor {m_book}+{m_char})")
        r.send(MSG_RPC, uint_msg(
            PLAYER_CHAR, CHAR_RPLY_LIMIT_IMPART,
            [a_book, m_book, m_char], [in_uid, out_uid]))
        # impartLimit lives in the General sync, so the "Number of
        # Inherit Remaining" tip goes stale without a resync.
        r.send(MSG_RPC, uint_msg(0x4C1872DD, 512, [],
                               [ps.general_json(r.state)]))
        r.send(MSG_RPC, uint_msg(PLAYER_CHAR, 528, [1, 1],
                               [ps.char_json(r.state)]))
        r.send(MSG_RPC, uint_msg(
            PLAYER_CHAR, CHAR_RPLY_SYNC_ID_DATA,
            list(ps.book_progress(r.state)),
            [json.dumps(ps.char_id_table(r.state),
                        separators=(",", ":"))]))
        if ctype == ps.INHERIT_COST_DIAMOND:
            r.send(MSG_RPC, sint_msg(0xBC8FDA7C, 512, [],
                                   [ps.currency_json(r.state)]))
        else:
            r.send(MSG_RPC, backpack_msg(
                84, [1],
                [ps.backpack_json(r.state, ps.BP_STORAGE_NORMAL)]))
    else:
        # No reply at all would wedge the panel, so answer anyway --
        # the client just rewrites the values it already has.
        log(f"    -> inherit REFUSED {out_uid!r} -> {in_uid!r} "
            f"(costType {ctype}) -- {why}")
        a = r.state["roster"].get(in_uid, {})
        m = r.state["roster"].get(out_uid, {})
        r.send(MSG_RPC, uint_msg(
            PLAYER_CHAR, CHAR_RPLY_LIMIT_IMPART,
            [int(a.get("limit_book", 0)),
             int(m.get("limit_book", 0)),
             int(m.get("limit_char", 0))], [in_uid, out_uid]))


@rpc(PLAYER_CHAR_SERVER, CHAR_REQ_LIMIT_UP)
def char_limit_up(r):
    # Skill Up ("Skill Awaken"). Identical wire shape to plus up:
    # strargs = [target uid, ...material uids], reply 537 is another
    # receivedOneCharAndRemove (534/535/536/537/545 all share it).
    uid = r.strargs[0] if r.strargs else ""
    mats = list(r.strargs[1:]) if len(r.strargs) > 1 else []
    ok, used, gained, coins = ps.skill_up(r.state, uid, mats)
    if ok:
        ps.bump_quest_counter(r.state, ps.QUEST_CASE_SKILL_UP)
        ps.save(r.state)
        r.send(MSG_RPC, quest_sync_msg(r.state))
        e = r.state["roster"].get(uid, {})
        log(f"    -> skill up {uid} -> limit "
            f"{ps.char_limit(e)} (book {e.get('limit_book')} + "
            f"char {e.get('limit_char')}, +{gained}, ate "
            f"{len(used)} for {coins} coins)")
    else:
        log(f"    -> skill up REFUSED for {uid!r} mats={mats} -- "
            f"in a formation, missing, at the limit cap, or not "
            f"enough coins")
    r.send(MSG_RPC, uint_msg(
        PLAYER_CHAR, CHAR_RPLY_LIMIT_UP, [],
        [ps.char_data_json(r.state, uid)] + (used if ok else [])))
    if ok:
        # Skill rank rides in charIDDic too (`skill` = char_limit),
        # so the Soulpedia would go stale without a 567 refresh.
        r.send(MSG_RPC, uint_msg(PLAYER_CHAR, 528, [1, 1],
                               [ps.char_json(r.state)]))
        r.send(MSG_RPC, uint_msg(
            PLAYER_CHAR, CHAR_RPLY_SYNC_ID_DATA,
            list(ps.book_progress(r.state)),
            [json.dumps(ps.char_id_table(r.state),
                        separators=(",", ":"))]))
        r.send(MSG_RPC, sint_msg(0xBC8FDA7C, 512, [],
                               [ps.currency_json(r.state)]))


@rpc(PLAYER_CHAR_SERVER, CHAR_REQ_PLUS_UP)
def char_plus_up(r):
    # Transcend (plus up). strargs = [target uid, ...material uids].
    # Reply 536 is receivedOneCharAndRemove: strargs[0] = updated
    # CharData, strargs[1..] = the consumed materials to delete.
    uid = r.strargs[0] if r.strargs else ""
    mats = list(r.strargs[1:]) if len(r.strargs) > 1 else []
    ok, used, pxp, coins = ps.transcend_char(r.state, uid, mats)
    if ok:
        ps.bump_quest_counter(r.state, ps.QUEST_CASE_TRANSCEND)
        ps.save(r.state)
        r.send(MSG_RPC, quest_sync_msg(r.state))
        e = r.state["roster"].get(uid, {})
        log(f"    -> transcend {uid} -> plus {e.get('plus')} "
            f"(pxp {e.get('pxp')}, maxLv {ps.char_max_lv(e)}, "
            f"ate {len(used)} casts for {pxp}pt / {coins} coins)")
    else:
        log(f"    -> transcend REFUSED for {uid!r} mats={mats} -- "
            f"in a formation, missing, or not enough coins")
    r.send(MSG_RPC, uint_msg(
        PLAYER_CHAR, CHAR_RPLY_PLUS_UP, [],
        [ps.char_data_json(r.state, uid)] + (used if ok else [])))
    if ok:
        r.send(MSG_RPC, uint_msg(PLAYER_CHAR, 528, [1, 1],
                               [ps.char_json(r.state)]))
        r.send(MSG_RPC, sint_msg(0xBC8FDA7C, 512, [],
                               [ps.currency_json(r.state)]))


@rpc(PLAYER_CHAR_SERVER, CHAR_REQ_RANK_UP)
def char_rank_up(r):
    # Rank Up. strargs = [uid], no intargs. Reply 535 shares
    # receivedOneCharAndRemove with level up (534), so strargs[0]
    # is the updated CharData.
    uid = r.strargs[0] if r.strargs else ""
    ok, gems, coins = ps.rank_up_char(r.state, uid)
    if ok:
        ps.bump_quest_counter(r.state, ps.QUEST_CASE_RANK_UP)
        ps.save(r.state)
        r.send(MSG_RPC, quest_sync_msg(r.state))
        e = r.state["roster"].get(uid, {})
        log(f"    -> rank up {uid} -> star {e.get('star')} "
            f"(maxLv {ps.char_max_lv(e)}, spent {gems} gems + "
            f"{coins} coins)")
    else:
        log(f"    -> rank up REFUSED for {uid!r} -- star out of "
            f"range, or not enough gems/coins")
    # Always reply, or the panel waits forever (PanelSell pattern).
    r.send(MSG_RPC, uint_msg(PLAYER_CHAR, CHAR_RPLY_RANK_UP, [],
                           [ps.char_data_json(r.state, uid)]))
    if ok:
        r.send(MSG_RPC, backpack_msg(
            84, [1],
            [ps.backpack_json(r.state, ps.BP_STORAGE_NORMAL)]))
        r.send(MSG_RPC, sint_msg(0xBC8FDA7C, 512, [],
                               [ps.currency_json(r.state)]))


@rpc(PLAYER_CHAR_SERVER, CHAR_REQ_SUPER_RANK_UP)
def char_super_rank_up(r):
    # EX Rank Up: star-6 casts, super_star 0..6. Coin-only for now -- the material
    # table the panel displays is served empty from the game-rule sync, so what the
    # player is shown is exactly what is charged (see charprogress.SUPER_RANKUP_COINS
    # for the owner-set ladder and the retail-data caveat).
    uid = r.strargs[0] if r.strargs else ""
    ok, coins = ps.super_rank_up_char(r.state, uid)
    if ok:
        ps.save(r.state)
        e = r.state["roster"].get(uid, {})
        log(f"    -> EX rank up {uid} -> super_star {e.get('super_star')} "
            f"(spent {coins} coins)")
    else:
        log(f"    -> EX rank up REFUSED for {uid!r} -- not star 6, maxed, "
            f"or not enough coins")
    # Always reply, or the panel waits forever (same rule as 279).
    r.send(MSG_RPC, uint_msg(PLAYER_CHAR, CHAR_RPLY_SUPER_RANK_UP, [],
                             [ps.char_data_json(r.state, uid)]))
    if ok:
        r.send(MSG_RPC, sint_msg(0xBC8FDA7C, 512, [],
                                 [ps.currency_json(r.state)]))


@rpc(PLAYER_CHAR_SERVER, CHAR_REQ_LEVEL_UP)
def char_level_up(r):
    # Level Training. intargs = how many of each trainer tier to
    # feed (index 0..4 = items 101..105), strargs = [target uid].
    #
    # The reply is cmd 534, handled by receivedOneCharAndRemove:
    # strargs[0] is the UPDATED CharData (deserialized and pushed
    # through AddChar, replacing the entry in charDic) and any
    # further strargs are uids to delete. Level training consumes
    # items rather than casts, so there is nothing to delete here.
    uid = r.strargs[0] if r.strargs else ""
    ok, cost, used = ps.level_up_char(r.state, uid, r.intargs)
    if not ok:
        log(f"    -> level up REFUSED for {uid!r} "
            f"(intargs={r.intargs}) -- missing trainers or coins")
        # Still reply, or PanelCharacterUpgrade waits forever the
        # same way PanelSell does.
        r.send(MSG_RPC, uint_msg(PLAYER_CHAR, CHAR_RPLY_LEVEL_UP, [],
                               [ps.char_data_json(r.state, uid)]))
    else:
        ps.bump_quest_counter(r.state, ps.QUEST_CASE_POWER_UP)
        ps.save(r.state)
        r.send(MSG_RPC, quest_sync_msg(r.state))
        entry = r.state["roster"].get(uid, {})
        log(f"    -> level up {uid} -> lv {entry.get('lv')} "
            f"xp {entry.get('xp')} (spent {cost} coins, {used})")
        r.send(MSG_RPC, uint_msg(PLAYER_CHAR, CHAR_RPLY_LEVEL_UP, [],
                               [ps.char_data_json(r.state, uid)]))
        r.send(MSG_RPC, backpack_msg(
            84, [1],
            [ps.backpack_json(r.state, ps.BP_STORAGE_NORMAL)]))
        r.send(MSG_RPC, sint_msg(0xBC8FDA7C, 512, [],
                               [ps.currency_json(r.state)]))


@rpc(PLAYER_CHAR_SERVER, CHAR_REQ_LOCK)
def char_lock(r):
    # RequestServerLock(uids) sends strargs only -- NO intargs -- so
    # the new state is ours to pick: it is a toggle. receivedLockChar
    # applies ONE uid per reply and uses Dictionary.get_Item, which
    # throws on an unknown uid, so send one message per uid we hold.
    changed = ps.toggle_char_lock(r.state, r.strargs)
    ps.save(r.state)
    log(f"    -> lock toggled {changed}")
    for uid, now in changed:
        r.send(MSG_RPC, uint_msg(PLAYER_CHAR, CHAR_RPLY_LOCK,
                               [now], [uid]))


@rpc(PLAYER_CHAR_SERVER, CHAR_REQ_CHAR_MAX)
def char_char_max(r):
    # RequestCharMax() sends no args. Case 533 assigns
    # PlayerCharData.addCharCount = intargs[0], so this is the roster
    # CAPACITY, not "max out a cast" as the name suggests.
    cap = ps.char_capacity(r.state)
    log(f"    -> char capacity add_char={cap}")
    r.send(MSG_RPC, uint_msg(PLAYER_CHAR, CHAR_RPLY_CHAR_MAX,
                           [cap], []))


@rpc(PLAYER_CHAR_SERVER, CHAR_REQ_DECOMPOSE)
def char_decompose(r):
    # RequestCharDecompose(List<string> decompose_uids). Same reply
    # shape as Unsummon: strargs = uids to drop from charDic,
    # intargs = FLAT [item id, amount, ...] for the reward popup.
    done, gain = ps.decompose_chars(r.state, r.strargs)
    if not done:
        log(f"    -> decompose refused for {list(r.strargs)}")
        r.send(MSG_RPC, uint_msg(
            PLAYER_CHAR, CHAR_RPLY_DECOMPOSE_FAIL, [], []))
    else:
        ps.save(r.state)
        log(f"    -> decompose {done} -> {gain}")
        pairs = [v for i, c in gain for v in (i, c)]
        r.send(MSG_RPC, uint_msg(PLAYER_CHAR,
                               CHAR_RPLY_DECOMPOSE, pairs, done))
        r.send(MSG_RPC, uint_msg(PLAYER_CHAR, 528, [1, 1],
                               [ps.char_json(r.state)]))
        buckets = {ps.item_bucket(i) for i, c in gain if i and c}
        if "backpack" in buckets:
            r.send(MSG_RPC, backpack_msg(
                84, [1],
                [ps.backpack_json(r.state, ps.BP_STORAGE_NORMAL)]))
        if "currency" in buckets:
            r.send(MSG_RPC, sint_msg(0xBC8FDA7C, 512, [],
                                   [ps.currency_json(r.state)]))


@rpc(PLAYER_CHAR_SERVER, CHAR_REQ_SET_SORT)
def char_set_sort(r):
    # RequestSetSort(index, type, down). There is no set_sort in
    # CharRpcClientCmd, so the client never waits -- just persist it
    # so the next login sync returns the same ordering.
    ix = r.intargs[0] if r.intargs else 0
    ty = r.intargs[1] if len(r.intargs) > 1 else 0
    dn = r.intargs[2] if len(r.intargs) > 2 else 0
    ps.set_char_sort(r.state, ix, ty, dn)
    ps.save(r.state)
    log(f"    -> sort slot {ix} = {ty}_{dn} (no reply expected)")


@rpc(PLAYER_CHAR_SERVER, CHAR_REQ_REMOVE_ALL_FORM)
def char_remove_all_form(r):
    # RequestServerRemoveFromAllFormation(uid). The reply carries the
    # REBUILT formation dicts: strargs[0] normal, strargs[1] arena
    # team. Both are indexed before any count check and both are
    # dereferenced straight after deserializing, so send two real
    # JSON objects -- "{}" for arena, which we do not model.
    uid = r.strargs[0] if r.strargs else ""
    forms = ps.remove_from_all_formations(r.state, uid)
    ps.save(r.state)
    log(f"    -> removed {uid} from all formations")
    r.send(MSG_RPC, uint_msg(
        PLAYER_CHAR, CHAR_RPLY_REMOVE_ALL_FORM, [],
        [json.dumps(forms, separators=(",", ":")), "{}"]))


@rpc(PLAYER_CHAR_SERVER, CHAR_REQ_WEAR_RUNE)
def char_wear_rune(r):
    # RequestWearRune(char_uid, equips): NO intargs, and
    # strargs = [...18 equip slots..., char_uid] with the uid LAST.
    # The client has already applied its change to the array, so we
    # validate and echo rather than trying to infer a slot.
    char_uid = r.strargs[-1] if r.strargs else ""
    want = list(r.strargs[:-1])
    try:
        slots, stolen = ps.wear_runes(r.state, char_uid, want)
    except (KeyError, ValueError) as exc:
        # No `char_wear_rune_fail` cmd exists, so there is nothing
        # honest to answer with -- log it and leave the array alone.
        log(f"    !! wear_rune refused for {char_uid!r}: {exc}")
    else:
        ps.save(r.state)
        worn = [u for u in slots if u]
        log(f"    -> {char_uid} wearing {len(worn)} equip(s): {worn}")
        # Whoever we took a piece off needs its own 549 FIRST --
        # receivedUpdateEquip only rewrites charDic[strargs.last],
        # so without this the old wearer keeps showing the
        # starshard until the next login sync.
        for other_uid, other_slots in stolen.items():
            log(f"    -> {other_uid} lost a piece to {char_uid}")
            r.send(MSG_RPC, uint_msg(
                PLAYER_CHAR, CHAR_RPLY_UPDATE_EQUIP, [],
                list(other_slots) + [other_uid]))
        # Exactly CHAR_EQUIP_SLOTS + 1 strargs, uid last, or
        # receivedUpdateEquip returns without a word.
        r.send(MSG_RPC, uint_msg(
            PLAYER_CHAR, CHAR_RPLY_UPDATE_EQUIP, [],
            slots + [char_uid]))


@rpc(PLAYER_CHAR_SERVER, CHAR_REQ_WEAR_BLOODPACT)
def char_wear_bloodpact(r):
    # RequestWearBloodPact(char_uid, equip): no intargs and
    # strargs = [char_uid, equip_uid] -- uid FIRST, the reverse of
    # 296. No slot index, so the server picks one of 12..14.
    char_uid = r.strargs[0] if r.strargs else ""
    equip_uid = r.strargs[1] if len(r.strargs) > 1 else ""
    try:
        slot, slots, stolen = ps.wear_bloodpact(
            r.state, char_uid, equip_uid)
    except (KeyError, ValueError) as exc:
        log(f"    !! wear_bloodpact refused for "
            f"{char_uid!r}: {exc}")
    else:
        ps.save(r.state)
        log(f"    -> {char_uid} bloodpact slot {slot} = "
            f"{equip_uid or '(cleared)'}")
        for other_uid, other_slots in stolen.items():
            log(f"    -> {other_uid} lost the pact to {char_uid}")
            r.send(MSG_RPC, uint_msg(
                PLAYER_CHAR, CHAR_RPLY_UPDATE_EQUIP, [],
                list(other_slots) + [other_uid]))
        r.send(MSG_RPC, uint_msg(
            PLAYER_CHAR, CHAR_RPLY_UPDATE_EQUIP, [],
            slots + [char_uid]))


@rpc(PLAYER_CHAR_SERVER, CHAR_REQ_SET_HELPER)
def char_set_helper(r):
    # RequestServerSetHelper(char_uid): strargs=[uid], no intargs.
    char_uid = r.strargs[0] if r.strargs else ""
    try:
        uid = ps.set_helper(r.state, char_uid)
    except ValueError as exc:
        log(f"    !! set_helper refused: {exc}")
    else:
        ps.save(r.state)
        log(f"    -> helper = {uid}")
        r.send(MSG_RPC, uint_msg(
            PLAYER_CHAR, CHAR_RPLY_SET_HELPER, [], [uid]))


@rpc(PLAYER_CHAR_SERVER, CHAR_REQ_SET_SHOWGIRL)
def char_set_showgirl(r):
    # RequestServerSetShowgirl(group, id, state, x, y, scale):
    # intargs=[group, id, state], strargs=["x_y_scale"].
    # The reply drops the group: receivedShowgirlData reads
    # intargs[0]=id, intargs[1]=state, strargs[0]=offset.
    sg_id = r.intargs[1] if len(r.intargs) > 1 else 0
    sg_state = r.intargs[2] if len(r.intargs) > 2 else 0
    offset = r.strargs[0] if r.strargs else ""
    try:
        sid, sstate, soff = ps.set_showgirl(
            r.state, sg_id, sg_state, offset)
    except ValueError as exc:
        log(f"    !! set_showgirl refused: {exc}")
    else:
        ps.save(r.state)
        log(f"    -> showgirl = {sid} state={sstate} "
            f"offset={soff!r}")
        r.send(MSG_RPC, uint_msg(
            PLAYER_CHAR, CHAR_RPLY_SET_SHOWGIRL,
            [sid, sstate], [soff]))


@rpc(PLAYER_CHAR_SERVER, CHAR_REQ_UNLOCK_SKIN)
def char_unlock_skin(r):
    # RequestUnlockSkin: intargs=[skinType], strargs=[char_uid].
    # The reply flips the flag on the per-CHARACTER-ID record, so it
    # carries [charId, skinType] and NO strargs.
    char_uid = r.strargs[0] if r.strargs else ""
    skin_type = r.intargs[0] if r.intargs else 0
    try:
        char_id = ps.unlock_skin(r.state, char_uid, skin_type)
    except (KeyError, ValueError) as exc:
        log(f"    !! unlock_skin refused for "
            f"{char_uid!r}: {exc}")
    else:
        ps.save(r.state)
        log(f"    -> char {char_id} unlocked CharSoulType "
            f"{skin_type}")
        r.send(MSG_RPC, uint_msg(
            PLAYER_CHAR, CHAR_RPLY_UNLOCK_SKIN,
            [char_id, skin_type], []))
        # The pedia record IS the unlock flag, so resend it or the
        # gallery reverts on the next rebuild.
        r.send(MSG_RPC, uint_msg(
            PLAYER_CHAR, CHAR_RPLY_SYNC_ID_DATA, [],
            [json.dumps(ps.char_id_table(r.state),
                        separators=(",", ":"))]))


@rpc(PLAYER_CHAR_SERVER, CHAR_REQ_SET_SKIN)
def char_set_skin(r):
    # RequestSetSkin: intargs=[skinType], strargs=[char_uid].
    # receivedSetSkin echoes both back onto charDic[uid].dbChar.skin.
    char_uid = r.strargs[0] if r.strargs else ""
    skin_type = r.intargs[0] if r.intargs else 0
    try:
        chosen = ps.set_skin(r.state, char_uid, skin_type)
    except (KeyError, ValueError) as exc:
        log(f"    !! set_skin refused for {char_uid!r}: {exc}")
    else:
        ps.save(r.state)
        log(f"    -> {char_uid} showing CharSoulType {chosen}")
        r.send(MSG_RPC, uint_msg(
            PLAYER_CHAR, CHAR_RPLY_SET_SKIN,
            [chosen], [char_uid]))


@rpc(PLAYER_CHAR_SERVER, CHAR_REQ_WEAR_SOULFRAG)
def char_wear_soulfrag(r):
    # RequestWearSoulFrag(char_uid, equip, itemAction):
    # strargs = [equip_uid, char_uid], intargs = [slot index],
    # where the index came from the client's own jump table at
    # 0x3703540 (action 101..109 -> 6..11 / 15..17).
    equip_uid = r.strargs[0] if r.strargs else ""
    char_uid = r.strargs[1] if len(r.strargs) > 1 else ""
    slot = r.intargs[0] if r.intargs else -1
    try:
        slots, stolen = ps.wear_soulmirror(
            r.state, char_uid, equip_uid, slot)
    except (KeyError, ValueError) as exc:
        log(f"    !! wear_soulfrag refused for "
            f"{char_uid!r}: {exc}")
    else:
        ps.save(r.state)
        log(f"    -> {char_uid} soulmirror slot {slot} = "
            f"{equip_uid or '(cleared)'}")
        for other_uid, other_slots in stolen.items():
            log(f"    -> {other_uid} lost the mirror "
                f"to {char_uid}")
            r.send(MSG_RPC, uint_msg(
                PLAYER_CHAR, CHAR_RPLY_UPDATE_EQUIP, [],
                list(other_slots) + [other_uid]))
        r.send(MSG_RPC, uint_msg(
            PLAYER_CHAR, CHAR_RPLY_UPDATE_EQUIP, [],
            slots + [char_uid]))


@rpc(PLAYER_CHAR_SERVER, CHAR_REQ_SELL)
def char_sell(r):
    # Unsummon -> "Mana Extract" (PanelSell action type 0).
    # strargs = the selected cast uids.
    #
    # THIS REPLY ALSO UNWEDGES THE PANEL. PanelSell gates both
    # CharListIconOnClickAction and OnCharSellClick on
    # `_charSellFlag`, which it clears when it sends this request
    # and only restores in OnCharUpdate / OnCharSellFailed -- i.e.
    # on our reply. Leave 291 unanswered and the panel soft-locks:
    # no selection, no button, and the lock survives leaving and
    # re-entering the panel because the instance is cached. Only a
    # game restart clears it.
    #
    # receivedCharSell reads strargs as the uids to drop from
    # charDic, and intargs as FLAT [item id, amount, ...] pairs for
    # the reward popup (it walks them two at a time).
    sold, gain = ps.sell_chars(r.state, r.strargs)
    ps.save(r.state)
    log(f"    -> unsummon {sold} -> {gain}")
    pairs = [v for item_id, amount in gain for v in (item_id, amount)]
    r.send(MSG_RPC, uint_msg(PLAYER_CHAR, CHAR_RPLY_SELL,
                           pairs, sold))
    # The roster shrank and the payout has to reach the cached bag
    # and currency, exactly as for quest rewards below.
    r.send(MSG_RPC, uint_msg(PLAYER_CHAR, 528, [1, 1],
                           [ps.char_json(r.state)]))
    buckets = {ps.item_bucket(i) for i, c in gain if i and c}
    if "backpack" in buckets:
        r.send(MSG_RPC, backpack_msg(
            84, [1],
            [ps.backpack_json(r.state, ps.BP_STORAGE_NORMAL)]))
    if "currency" in buckets:
        r.send(MSG_RPC, sint_msg(0xBC8FDA7C, 512, [],
                               [ps.currency_json(r.state)]))


@rpc(PLAYER_CHAR_SERVER, CHAR_REQ_BOOK_RANK_UP)
def char_book_rank_up(r):
    # The Soulpedia's `RANK UP!` button. Soul Link rank is CLAIMED,
    # not derived: the score accumulates on its own but the rank
    # only moves when the player presses this, which is why live
    # footage shows RANK 97 against a score already past rank 100.
    # One press claims EVERY rank the score has earned, not one --
    # confirmed against live footage. receivedBookRankUp agrees: it
    # saves the OLD rank and dispatches CharEvent 22 with it so the
    # UI can animate old -> new, which is only meaningful when the
    # jump can be bigger than a single rank.
    sum_xp = ps.book_sum_xp(r.state)
    earned = ps.book_rank_for(sum_xp)
    cur = int(r.state.get("book_rank", 0))
    new = earned
    if new != cur:
        r.state["book_rank"] = new
        ps.save(r.state)
    rank, sum_xp, left_xp = ps.book_progress(r.state)
    log(f"    -> soul link rank up {cur} -> {rank} "
        f"(score {sum_xp}, earned rank {earned})")
    # receivedBookRankUp indexes intargs 0..3, so all FOUR must be
    # present; it applies [0] -> bookRank and [2] -> bookLeftXp.
    r.send(MSG_RPC, uint_msg(
        PLAYER_CHAR, CHAR_RPLY_BOOK_RANK_UP,
        [rank, sum_xp, left_xp, 0], []))


# ---- Backpack --------------------------------------------------------------------------
@rpc(BACKPACK_SERVER, BACKPACK_REQ_ENCHANT_GEM)
def backpack_enchant_gem(r):
    # SendEnchantGemReq(itemUID, cnt): intargs=[levels],
    # strargs=[rune uid]. The reply (100) is a bare ack --
    # HandleEnchantGemRply is a single RET -- so everything the
    # client displays afterwards has to come from the cmd-145
    # BackpackChange push and a currency sync.
    uid = r.strargs[0] if r.strargs else ""
    levels = r.intargs[0] if r.intargs else 0
    try:
        entry, gained, cost = ps.upgrade_rune(r.state, uid, levels)
    except (LookupError, ValueError) as exc:
        log(f"    !! gem upgrade refused for {uid!r}: {exc}")
    else:
        # Cases 21 (levels in total), 26 (best level reached) and
        # 27 (how many shards at level >= v1) all hang off this
        # one action -- see bump_rune_upgrade_quests.
        qtouched = ps.bump_rune_upgrade_quests(r.state, gained)
        ps.save(r.state)
        log(f"    -> {uid} +{gained} lv "
            f"(now {entry['attr'][ps.RUNE_ATTR_LEVEL]}) "
            f"for {cost} coins")
        if qtouched:
            log(f"    -> starshard quest counters {qtouched}")
        r.send(MSG_RPC, backpack_msg(
            BACKPACK_RPLY_ENCHANT_GEM, [0], []))
        # BackpackEvent 1 is the only event an already-open panel
        # refreshes on; the storage sync (84-87) raises 4 instead.
        r.send(MSG_RPC, backpack_msg(
            BACKPACK_CHANGE, [0],
            [ps.backpacks_all_json(
                r.state, {ps.BP_STORAGE_EQUIPMENT}),
             ps.backpack_info_json(r.state)]))
        r.send(MSG_RPC, sint_msg(0xBC8FDA7C, 512, [],
                               [ps.currency_json(r.state)]))
        if qtouched:
            r.send(MSG_RPC, quest_sync_msg(r.state))


@rpc(BACKPACK_SERVER, BACKPACK_REQ_EQUIP_LOCK)
def backpack_equip_lock(r):
    # SendEquipLockReq(equip_uid, toLock): intargs=[toLock],
    # strargs=[uid]. Absolute, not a toggle -- the client already
    # computed 1 - attr["l"].
    uid = r.strargs[0] if r.strargs else ""
    to_lock = r.intargs[0] if r.intargs else 0
    try:
        storage, entry = ps.set_equip_lock(r.state, uid, to_lock)
    except LookupError as exc:
        log(f"    !! equip lock refused: {exc}")
    else:
        ps.save(r.state)
        log(f"    -> {uid} lock={to_lock} (storage {storage})")
        # 106 only moves the client's _lockCount; the flag itself
        # rides in attr["l"], so push the storage too.
        r.send(MSG_RPC, backpack_msg(
            BACKPACK_RPLY_EQUIP_LOCK, [to_lock], [uid]))
        r.send(MSG_RPC, backpack_msg(
            BACKPACK_CHANGE, [0],
            [ps.backpacks_all_json(r.state, {storage}),
             ps.backpack_info_json(r.state)]))


@rpc(BACKPACK_SERVER, BACKPACK_REQ_DECOMPOSE_BLOODPACT)
def backpack_decompose_bloodpact(r):
    # SendDecomposeBloodpactReq(uid_list): strargs = the pact uids,
    # no intargs. Opens a PanelWaitingBlock, so always answer.
    try:
        reward, gone, affected = ps.dismantle_bloodpacts(
            r.state, list(r.strargs))
    except (LookupError, ValueError) as exc:
        log(f"    !! dismantle refused: {exc}")
        r.send(MSG_RPC, backpack_msg(
            BACKPACK_RPLY_DECOMPOSE_BLOODPACT, [0], ["[]"]))
    else:
        ps.save(r.state)
        log(f"    -> dismantled {len(r.strargs)} pact(s) "
            f"-> {reward}")
        for other_uid, other_slots in affected.items():
            log(f"    -> {other_uid} lost a destroyed piece")
            r.send(MSG_RPC, uint_msg(
                PLAYER_CHAR, CHAR_RPLY_UPDATE_EQUIP, [],
                list(other_slots) + [other_uid]))
        r.send(MSG_RPC, backpack_msg(
            BACKPACK_RPLY_DECOMPOSE_BLOODPACT, [1],
            [json.dumps(reward, separators=(",", ":"))]))
        r.send(MSG_RPC, backpack_msg(
            BACKPACK_CHANGE, [0],
            [ps.backpacks_all_json(
                r.state, {ps.BP_STORAGE_BLOODPACT,
                        ps.BP_STORAGE_NORMAL},
                {ps.BP_STORAGE_BLOODPACT: gone}),
             ps.backpack_info_json(r.state)]))
        r.send(MSG_RPC, sint_msg(0xBC8FDA7C, 512, [],
                               [ps.currency_json(r.state)]))


@rpc(BACKPACK_SERVER, BACKPACK_REQ_DECOMPOSE_SOULFRAG)
def backpack_decompose_soulfrag(r):
    # SendDecomposeSoulFragReq(uid_list): strargs = the mirror uids,
    # no intargs. ALWAYS answer -- the request opened a
    # PanelWaitingBlock and only cmd 120 closes it.
    try:
        reward, gone, affected = ps.dismantle_soulmirrors(
            r.state, list(r.strargs))
    except (LookupError, ValueError) as exc:
        log(f"    !! soulmirror dismantle refused: {exc}")
        # intargs[0] != 1 skips the popup and falls straight through
        # to PanelWaitingBlock.Close(), which is the clean way to
        # unblock the UI on a refusal.
        r.send(MSG_RPC, backpack_msg(
            BACKPACK_RPLY_DECOMPOSE_SOULFRAG, [0], []))
    else:
        ps.save(r.state)
        log(f"    -> dismantled {len(r.strargs)} soulmirror(s) "
            f"-> {reward}")
        for other_uid, other_slots in affected.items():
            log(f"    -> {other_uid} lost a destroyed piece")
            r.send(MSG_RPC, uint_msg(
                PLAYER_CHAR, CHAR_RPLY_UPDATE_EQUIP, [],
                list(other_slots) + [other_uid]))
        # HandleDecomposeSoulFragRply (0x18EBD60): intargs[0] must
        # be 1, then it RemoveAt(0)s that flag and walks whatever is
        # left in PAIRS -- [itemId, amount, itemId, amount, ...] --
        # building one ItemStruct each for the reward popup. The
        # pairs ride in intargs; unlike the bloodpact reply there is
        # no JSON strarg at all, and it takes `size >> 1` pairs so a
        # trailing odd element would be dropped silently.
        flat = [n for pair in reward for n in pair]
        r.send(MSG_RPC, backpack_msg(
            BACKPACK_RPLY_DECOMPOSE_SOULFRAG, [1] + flat, []))
        # 145 MERGES, so the dismantled slots need iid-0 tombstones
        # or their icons stay on screen; storage 1 carries the
        # refunded material.
        r.send(MSG_RPC, backpack_msg(
            BACKPACK_CHANGE, [0],
            [ps.backpacks_all_json(
                r.state, {ps.BP_STORAGE_SOULFRAG,
                        ps.BP_STORAGE_NORMAL},
                {ps.BP_STORAGE_SOULFRAG: gone},
                only={ps.BP_STORAGE_SOULFRAG: []}),
             ps.backpack_info_json(r.state)]))


@rpc(BACKPACK_SERVER, BACKPACK_REQ_TRANSMUTE_SOULFRAG)
def backpack_transmute_soulfrag(r):
    # SendTransmuteSoulFragReq(uid_list): strargs = the mirrors to
    # fuse, no intargs. PanelWaitingBlock again -- always answer.
    try:
        new, gone, coins, affected = ps.fuse_soulmirrors(
            r.state, list(r.strargs))
    except (LookupError, ValueError) as exc:
        log(f"    !! soulmirror fuse refused: {exc}")
        r.send(MSG_RPC, backpack_msg(
            BACKPACK_RPLY_TRANSMUTE_SOULFRAG, [0], []))
    else:
        ps.save(r.state)
        log(f"    -> fused {len(r.strargs)} soulmirror(s) for "
            f"{coins} coins -> item {new['iid']} ({new['uid']})")
        for other_uid, other_slots in affected.items():
            log(f"    -> {other_uid} lost a destroyed piece")
            r.send(MSG_RPC, uint_msg(
                PLAYER_CHAR, CHAR_RPLY_UPDATE_EQUIP, [],
                list(other_slots) + [other_uid]))
        # HandleTransmuteSoulFragRply (0x18EBF9C): intargs[0] == 1,
        # then it reads intargs[1] as the item id and intargs[2] as
        # the amount -- ONE ItemStruct, no loop. **All three ints
        # must be present**: it indexes [1] and [2] behind explicit
        # size checks that throw ArgumentOutOfRange, unlike 120
        # which tolerates a bare [1].
        r.send(MSG_RPC, backpack_msg(
            BACKPACK_RPLY_TRANSMUTE_SOULFRAG,
            [1, int(new["iid"]), 1], []))
        r.send(MSG_RPC, backpack_msg(
            BACKPACK_CHANGE, [0],
            [ps.backpacks_all_json(
                r.state, {ps.BP_STORAGE_SOULFRAG},
                {ps.BP_STORAGE_SOULFRAG: gone},
                only={ps.BP_STORAGE_SOULFRAG: [new["sid"]]}),
             ps.backpack_info_json(r.state)]))
        r.send(MSG_RPC, sint_msg(0xBC8FDA7C, 512, [],
                               [ps.currency_json(r.state)]))


@rpc(BACKPACK_SERVER, BACKPACK_REQ_MIX_BLOODPACT)
def backpack_mix_bloodpact(r):
    # SendMixBloodpactReq(fromUID, toUID, fromIndex, toIndex):
    # intargs=[fromIndex, toIndex], strargs=[fromUID, toUID],
    # slot indices 1-based onto bid_N.
    from_uid = r.strargs[0] if r.strargs else ""
    to_uid = r.strargs[1] if len(r.strargs) > 1 else ""
    from_i = r.intargs[0] if r.intargs else 0
    to_i = r.intargs[1] if len(r.intargs) > 1 else 0
    try:
        tgt, skill, coins, gone, affected = ps.mix_bloodpact(
            r.state, from_uid, to_uid, from_i, to_i)
    except (LookupError, ValueError) as exc:
        log(f"    !! forge refused: {exc}")
        # Still answer, or PanelWaitingBlock never closes.
        r.send(MSG_RPC, backpack_msg(
            BACKPACK_RPLY_MIX_BLOODPACT, [0], []))
    else:
        ps.save(r.state)
        log(f"    -> forged skill {skill} from {from_uid}[{from_i}]"
            f" into {to_uid}[{to_i}] for {coins} coins")
        for other_uid, other_slots in affected.items():
            log(f"    -> {other_uid} lost a destroyed piece")
            r.send(MSG_RPC, uint_msg(
                PLAYER_CHAR, CHAR_RPLY_UPDATE_EQUIP, [],
                list(other_slots) + [other_uid]))
        r.send(MSG_RPC, backpack_msg(
            BACKPACK_RPLY_MIX_BLOODPACT, [1], []))
        r.send(MSG_RPC, backpack_msg(
            BACKPACK_CHANGE, [0],
            [ps.backpacks_all_json(
                r.state, {ps.BP_STORAGE_BLOODPACT},
                {ps.BP_STORAGE_BLOODPACT: [gone]}),
             ps.backpack_info_json(r.state)]))
        r.send(MSG_RPC, sint_msg(0xBC8FDA7C, 512, [],
                               [ps.currency_json(r.state)]))


@rpc(BACKPACK_SERVER, BACKPACK_REQ_ENHANCE_BLOODPACT)
def backpack_enhance_bloodpact(r):
    # SendEnhanceBloodpactReq(itemUID, cnt): intargs=[levels],
    # strargs=[pact uid]. Reply is a bare ack; the client only
    # updates from the 145 push and the currency sync.
    uid = r.strargs[0] if r.strargs else ""
    levels = r.intargs[0] if r.intargs else 0
    try:
        entry, gained, coins = ps.upgrade_bloodpact(
            r.state, uid, levels)
    except (LookupError, ValueError) as exc:
        log(f"    !! bloodpact upgrade refused for "
            f"{uid!r}: {exc}")
    else:
        ps.save(r.state)
        log(f"    -> {uid} +{gained} lv "
            f"(now {entry['attr'][ps.RUNE_ATTR_LEVEL]}) "
            f"for {coins} coins")
        r.send(MSG_RPC, backpack_msg(
            BACKPACK_RPLY_ENHANCE_BLOODPACT, [0], []))
        r.send(MSG_RPC, backpack_msg(
            BACKPACK_CHANGE, [0],
            [ps.backpacks_all_json(
                r.state, {ps.BP_STORAGE_BLOODPACT}),
             ps.backpack_info_json(r.state)]))
        r.send(MSG_RPC, sint_msg(0xBC8FDA7C, 512, [],
                               [ps.currency_json(r.state)]))


@rpc(BACKPACK_SERVER, BACKPACK_REQ_ENHANCE_SOULFRAG)
def backpack_enhance_soulfrag(r):
    # SendEnhanceSoulFragReq(itemUID, cnt): intargs=[levels],
    # strargs=[mirror uid]. Storage 3 AND storage 1 both change
    # (the mirror levels, the Soul Essence is spent), so the 145
    # push carries both.
    uid = r.strargs[0] if r.strargs else ""
    levels = r.intargs[0] if r.intargs else 0
    try:
        entry, gained, coins, essence = ps.upgrade_soulmirror(
            r.state, uid, levels)
    except (LookupError, ValueError) as exc:
        log(f"    !! soulmirror upgrade refused for "
            f"{uid!r}: {exc}")
    else:
        ps.save(r.state)
        log(f"    -> {uid} +{gained} lv "
            f"(now {entry['attr'][ps.RUNE_ATTR_LEVEL]}) for "
            f"{coins} coins + {essence} essence")
        # **intargs[0] MUST be 1.** HandleEnhanceSoulFragRply
        # (0x18EBC14) treats anything else as failure: it skips
        # straight to PanelWaitingBlock.Close() and returns, which
        # looks exactly like the click doing nothing. On 1 it
        # deserializes strargs[0] as a BackpackItemData, converts it
        # with BackpackItemDataToItemStructGem and dispatches
        # BackpackEvent 7 -- the event ShowEnhanceResult listens on.
        r.send(MSG_RPC, backpack_msg(
            BACKPACK_RPLY_ENHANCE_SOULFRAG, [1],
            [json.dumps(entry, separators=(",", ":"))]))
        r.send(MSG_RPC, backpack_msg(
            BACKPACK_CHANGE, [0],
            [ps.backpacks_all_json(
                r.state,
                {ps.BP_STORAGE_SOULFRAG, ps.BP_STORAGE_NORMAL}),
             ps.backpack_info_json(r.state)]))
        r.send(MSG_RPC, sint_msg(0xBC8FDA7C, 512, [],
                               [ps.currency_json(r.state)]))


@rpc(BACKPACK_SERVER, BACKPACK_REQ_QUERY_BOX)
def backpack_query_box(r):
    # RequesQueryBoxList(itemId) -> intargs=[item id].
    # HandleQueryBoxRply (0x18EC148) reads strargs[0] as
    # List<List<uint>> and calls
    # PanelItemInfo.ShowBoxItemInfoPopup(intargs[0], list) --
    # note intargs[0] there is a **box_type**, not the item id.
    #
    # Box CONTENTS are not in the client data. item 1001 is
    # `_class 2` (box) with `_param1 5211`, and 5211 resolves to an
    # equipment row whose suit has 257 members -- the actual drop
    # table was live-ops, like the gacha boxes and the roulette. So
    # answer with an EMPTY list: ShowMultipleItemInfo takes the
    # multi-item path (a null list would throw, an empty one is
    # fine), the popup opens with the item's own name/description
    # and an empty grid, and it can be dismissed. Inventing plausible
    # contents would show the player a preview that is simply wrong.
    item_id = r.intargs[0] if r.intargs else 0
    # Box contents are OUR data -- they were live-ops and are in no
    # design form -- so answer from the same tables a purchase pays
    # out of. That is what keeps Drop Info honest: what the preview
    # lists is exactly what buying hands over. An unknown box still
    # answers with an empty list, which opens the popup with the
    # item's own name and an empty grid rather than throwing.
    contents = ps.box_contents(item_id)
    log(f"    -> box {item_id}: {len(contents)} entries")
    r.send(MSG_RPC, backpack_msg(
        BACKPACK_RPLY_QUERY_BOX, [item_id],
        [json.dumps(contents, separators=(",", ":"))]))


# ---- Shop ------------------------------------------------------------------------------
@rpc(SHOP_SERVER, SHOP_REQ_SYNC)
def shop_sync(r):
    # intargs = [refreshFlag, ShopVersion], and the client tells us
    # which case it wants: LOGIN sends [0, 0], the store panel sends
    # [1, 1]. Reply intargs[0] picks the event HandleLoginSync
    # dispatches -- 0 -> OPEN_SHOP_FINISH(1), non-zero ->
    # UPDATE_SHOP_LIST(12). The login sync WAITS on
    # OPEN_SHOP_FINISH, so hardcoding 1 hangs the whole login on
    # "Subsystem 'PlayerShop' still in syncing"; but the store panel
    # needs UPDATE_SHOP_LIST or it never rebuilds its banner list.
    # Echoing the flag serves both.
    #
    # ShopVersion must DIFFER from the client's current value or
    # HandleLoginSync skips the rebuild entirely, so bump it.
    flag = r.intargs[0] if r.intargs else 0
    log(f"    -> shop sync (flag {flag} -> ShopEvent "
        f"{'UPDATE_SHOP_LIST' if flag else 'OPEN_SHOP_FINISH'})")
    r.send(MSG_RPC, uint_msg(
        SHOP_CLIENT, SHOP_RPLY_SYNC, [flag, shop_version()],
        [ps.shop_json(), "{}"]))


@rpc(SHOP_SERVER, SHOP_REQ_BUY)
def shop_buy(r):
    # SendBuyCmd(goodsID, count) -- no shop id, goods ids are global.
    gid = r.intargs[0] if r.intargs else 0
    cnt = r.intargs[1] if len(r.intargs) > 1 else 1
    # Snapshot storage 2 so a purchase that rolled STARSHARDS (the luckybags, the
    # Soul Altar cards, a selector) can push the equipment sync below. The panel is
    # cached from login exactly like the bag, and without the push a player opened
    # the Starshards list to yesterday's inventory -- which is also what made the
    # bulk-buy popup's single-shard lie look true.
    eq_before = len((r.state.get("backpack") or {}).get(
        str(ps.BP_STORAGE_EQUIPMENT), {}))
    ok, shop_id, why, new_chars = ps.buy_shop_goods(
        r.state, gid, cnt)
    if ok:
        ps.save(r.state)
        log(f"    -> bought {cnt}x goods {gid} from shop {shop_id}"
            + (f", cast reward {new_chars}" if new_chars else ""))
    else:
        log(f"    -> buy REFUSED goods {gid} x{cnt} -- {why}")
    # Reply 513 (case 513 in PlayerShop.OnClientCmdReceived):
    #   intargs[0] = SHOP id   -- looked up in _shopDic
    #   intargs[1] = goods id
    #   intargs[2] = granted ITEM id    } only read when Count >= 3;
    #   intargs[3] = granted ITEM count } they build the List<ItemStruct>
    #                                     behind the "you received"
    #                                     popup, which is why a
    #                                     2-int reply bought the item
    #                                     silently with no animation.
    #   strargs[0] = updated Dictionary<int, GoodsBuyData>
    item_id, item_cnt = ps.goods_reward(r.state, gid, cnt)
    # A BUNDLE pays several things, so its confirmation goes out as
    # a drop-item popup listing every line. Reply 513 then carries
    # only two intargs -- with fewer than three it deliberately
    # shows nothing, which is what stops the two popups stacking.
    lines = ps.goods_bundle_lines(r.state, gid) if ok else []
    r.send(MSG_RPC, uint_msg(
        SHOP_CLIENT, SHOP_RPLY_BUY,
        ([shop_id or 0, gid] if len(lines) > 1
         else [shop_id or 0, gid, item_id, item_cnt]),
        [ps.shop_bought_json(r.state, shop_id or 0)]))
    if len(lines) > 1:
        r.send(MSG_RPC, backpack_msg(
            BACKPACK_RPLY_DROP_ITEM, [],
            [json.dumps({str(i): c for i, c in lines},
                        separators=(",", ":"))]))
    if ok:
        r.send(MSG_RPC, sint_msg(0xBC8FDA7C, 512, [],
                               [ps.currency_json(r.state)]))
        r.send(MSG_RPC, backpack_msg(
            84, [1],
            [ps.backpack_json(r.state, ps.BP_STORAGE_NORMAL)]))
        # A ★5 card on the Medal of Pride tab is an `_action 1`
        # CAST, so it arrives the same way a quest cast reward
        # does -- Char `create`, which stores it and plays the
        # single-pull reveal. See CHAR_RPLY_CREATE.
        if new_chars:
            r.send(MSG_RPC, uint_msg(
                PLAYER_CHAR, CHAR_RPLY_CREATE, [],
                [ps.char_create_json(r.state, new_chars)]))
        # Storage 2 grew: the purchase paid starshards. Same message pair the
        # battle-drop path sends -- the bare storage sync (85) carries the list but
        # NOT the info rows the "Inventory n/999" counter reads, so it has to be
        # 145 with backpack_info (see the rune-drop note in battle_end_reward).
        if len((r.state.get("backpack") or {}).get(
                str(ps.BP_STORAGE_EQUIPMENT), {})) != eq_before:
            r.send(MSG_RPC, backpack_msg(
                BACKPACK_CHANGE, [0],
                [ps.backpacks_all_json(r.state, {ps.BP_STORAGE_EQUIPMENT}),
                 ps.backpack_info_json(r.state)]))
        # Stamina bundles pay ENERGY, which the client caches
        # from the login sync like everything else.
        r.send(MSG_RPC, uint_msg(0xAE487D79, 512, [],
                               [ps.energy_json(r.state)]))
        # buy_shop_goods credited any "go and exchange X" quest
        # watching this goods id. The counter only becomes visible
        # -- and the goal only becomes claimable -- once the client
        # is told: AnalysisQuest rebuilds the claimable list from
        # this payload. Without it the player buys the item and the
        # goal sits there unchanged.
        r.send(MSG_RPC, quest_sync_msg(r.state))


@rpc(SHOP_SERVER, SHOP_REQ_GOODS_TO_SHOP)
def shop_goods_to_shop(r):
    # "Which shop sells goods N, and which tab is it on?"
    # EnterSpecificStore needs BOTH, and the handler bails unless
    # intargs has two entries -- one is not a partial answer, it is
    # no answer. A goods id we do not sell gets no reply, since
    # navigating somewhere arbitrary is worse than not moving.
    goods_id = r.intargs[0] if r.intargs else 0
    shop_id, row = ps.find_shop_goods(r.state, goods_id)
    if row:
        log(f"    -> goods {goods_id} is in shop {shop_id} "
            f"tab {row[9]}")
        r.send(MSG_RPC, uint_msg(
            SHOP_CLIENT, SHOP_RPLY_GOODS_TO_SHOP,
            [shop_id, row[9]], []))
    else:
        log(f"    -> goods {goods_id} is in no shop we serve")


@rpc(SHOP_SERVER, SHOP_REQ_QUERY_COUPON)
def shop_query_coupon(r):
    # Drop Info on a selector. UNANSWERED THIS LOCKS THE CLIENT:
    # the popup is already open behind a modal overlay and only
    # the reply builds its contents, so the player is left with an
    # undismissable dark screen. Reply even when we do not model
    # that selector -- an empty list opens the popup with the
    # item's own name and an empty grid, which closes normally.
    item_id = r.intargs[0] if r.intargs else 0
    contents = ps.box_contents(item_id)
    log(f"    -> selector {item_id}: {len(contents)} choices")
    r.send(MSG_RPC, uint_msg(
        SHOP_CLIENT, SHOP_RPLY_QUERY_COUPON, [item_id],
        [json.dumps(contents, separators=(",", ":"))]))


@rpc(SHOP_SERVER, SHOP_REQ_SYNC_GOODS)
def shop_sync_goods(r):
    # Opening a store tab. Without this the panel calls
    # PanelWaitingBlock.Open(-1.0, 0) -- an indefinite, input-blocking
    # overlay with NO timeout -- and waits here forever, which locks
    # the whole client.
    shop_id = r.intargs[0] if r.intargs else 0
    sync_bought = r.intargs[1] if len(r.intargs) > 1 else 0
    log(f"    -> shop goods sync for shop {shop_id}")
    r.send(MSG_RPC, uint_msg(
        SHOP_CLIENT, SHOP_RPLY_SYNC_GOODS,
        [shop_id, sync_bought],
        ps.shop_goods_json(r.state, shop_id)))



# ---- Stage -----------------------------------------------------------------------------
@rpc(PLAYER_STAGE_SERVER, STAGE_REQ_AVG_SYNC)
def stage_avg_sync(r):
    # HandleAVGSyncReplyCmd wants EXACTLY 4 ints, and it **SKIPS
    # intArgs[0]**:
    #
    #     _avgRecord[0] = intArgs[1]
    #     _avgRecord[1] = intArgs[2]
    #     _avgRecord[2] = intArgs[3]
    #
    # so the payload is shifted by one and slot 0 is unread. Sending
    # [chosen, unlocks, 0, 0] therefore landed `unlocks` (4321) in
    # the LOCKED-OPTION field and 0 in the unlock digits: 10^(4321-1)
    # overflows to infinity, the digit lookup yields 0, and
    # UpdateAVGOptionLockState's else-branch locks nothing at all --
    # every option stayed selectable no matter what we put in [0].
    # That is why a decided scene re-opened even once the value
    # itself was right.
    #
    # _avgRecord[0] -- the option already chosen, **1-BASED**, 0 for
    #   undecided. UpdateAVGOptionLockState computes 10^(v-1) to pick
    #   the unlock digit, and treats <= 0 as "nothing chosen".
    #   The CHOICE REQUEST is 0-based (RequestServerAvgSelectOption
    #   passes SelectedIndex straight into EndingOptions[]), so the
    #   two directions disagree -- hence avg_choice_wire's +1.
    # _avgRecord[1] -- which options are UNLOCKED, as decimal digits:
    #   digit i is `tag[1] / 10^i % 10` and unlocks
    #   _btnOptions[digit - 1]. 4321 unlocks options 1..4; scenes with
    #   fewer buttons never read the higher digits. 0 locks the lot.
    diff = int(r.state.get("avg_difficulty", 1))
    chosen, unlocks = ps.avg_sync_tags(r.state, r.rid, diff)
    log(f"    -> avg sync reply (avg {r.rid}, difficulty {diff}, "
        f"locked option {chosen or 'none'}, unlock mask {unlocks})")
    r.send(MSG_RPC, uint64_msg(PLAYER_STAGE, STAGE_RPLY_AVG_SYNC,
                             [0, chosen, unlocks, 0],
                             [], req_id=r.rid))


@rpc(PLAYER_STAGE_SERVER, STAGE_REQ_AVG_CHOICE)
def stage_avg_choice(r):
    # MUST be exactly 4 ints: HandleAVGChoice only calls
    # PanelAvg.SetRewardInfo(currencySP, value, charID, favour)
    # on that path, and SetRewardInfo is what lets the scene
    # continue -- any other arg count hits a bare `return` and
    # the AVG hangs on the choice.
    #
    # [currencyType, currencyValue, charID, fexp]. charID is a
    # DesignRoleModelInfoForm row -- an ordinary char id, NOT the
    # avg_role id an older note here guessed at.
    #
    # Which option pays what is NOT recoverable: the per-option
    # values lived on the original server and the `avg` design form
    # is not even in our pack. KARMA_REWARDS is therefore keyed off
    # footage; anything not in it falls back to the default so the
    # story still pays out and keeps moving. The avg id is logged so
    # new decisions can be added as they are observed.
    # Unlike the AVG *sync* request, which carries the scene in the
    # request id, RequestServerAvgSelectOption puts BOTH values in
    # intargs -- [avgID, optionIndex] -- and leaves the request id 0.
    # The option index is 0-based.
    avg_id = r.intargs[0] if r.intargs else 0
    option = r.intargs[1] if len(r.intargs) > 1 else 0
    cur_type, cur_val, char_id, fexp = ps.karma_reward(avg_id, option)
    # A scene pays once. Re-deciding is only possible on another
    # difficulty, and set_avg_choice is what enforces that.
    diff = int(r.state.get("avg_difficulty", 1))
    first_time = ps.set_avg_choice(r.state, avg_id, option, diff)
    if not first_time:
        cur_val = fexp = 0
    if cur_val:
        ps.grant_currency(r.state, cur_type, cur_val)
    karma = ps.grant_karma(r.state, char_id, fexp) if fexp else None
    ps.save(r.state)
    log(f"    -> avg choice reply (avg {avg_id} diff {diff}, "
        f"option {option}"
        f"{'' if first_time else ', ALREADY DECIDED - no payout'}): "
        f"currency {cur_type}x{cur_val}, char {char_id} +{fexp} "
        f"karma -> {karma}")
    r.send(MSG_RPC, uint64_msg(PLAYER_STAGE, STAGE_RPLY_AVG_CHOICE,
                             [cur_type, cur_val, char_id, fexp], [],
                             req_id=r.rid))
    # the banner is display-only; the grant only sticks if the
    # currency and the CharIDData karma are pushed back
    if cur_val:
        r.send(MSG_RPC, sint_msg(0xBC8FDA7C, 512, [],
                               [ps.currency_json(r.state)]))
    if fexp:
        r.send(MSG_RPC, uint_msg(0x771EA36E, 528, [1, 1],
                               [ps.char_json(r.state)]))
    # Crossing a Karma rank pays that rank's Rank Bonus row, and a
    # single grant can cross several at once. Push whatever buckets
    # they landed in or the payout exists only server-side.
    for _b in karma_reward_msgs(r.state, karma):
        r.send(MSG_RPC, _b)


@rpc(PLAYER_STAGE_SERVER, STAGE_REQ_AUTO_START, STAGE_REQ_AUTO_SYNC, STAGE_REQ_AUTO_STOP)
def stage_auto_start(r):
    now = int(time.time())
    if r.cmd == STAGE_REQ_AUTO_START:
        stage_id = r.intargs[0] if r.intargs else 0
        count = r.intargs[1] if len(r.intargs) > 1 else 1
        coupon = bool(r.intargs[2]) if len(r.intargs) > 2 else False
        ok, why = ps.autorun_start(r.state, stage_id, count,
                                   coupon, now)
        if not ok:
            log(f"    -> auto play REFUSED {stage_id} x{count} "
                f"-- {why}")
            r.send(MSG_RPC, stage_sync_msg(r.state))
            return
        ps.save(r.state)
        job = r.state["autorun"]
        log(f"    -> auto play started: stage {stage_id} x{count}"
            f"{' (express)' if coupon else ''}, due in "
            f"{job['duetime'] - now}s")
        # NO toast here -- 401 says "Completed", which is a lie
        # until the timer runs out. The syncs below are what tell
        # the panel a sweep is running.
    elif r.cmd == STAGE_REQ_AUTO_STOP:
        stopped = ps.autorun_cancel(r.state)
        if stopped:
            elapsed = max(0, now - int(stopped["starttime"]))
            done = ps.autorun_runs_elapsed(stopped, now)
            paid = autorun_payout(r.state, stopped["stage_id"], done)
            ps.save(r.state)
            log(f"    -> auto play stopped: stage "
                f"{stopped['stage_id']} after {done}/"
                f"{stopped['count']} runs ({elapsed}s)")
            # EXACTLY three intargs, or HandleAutoStop bails.
            r.send(MSG_RPC, uint64_msg(
                PLAYER_STAGE, STAGE_RPLY_AUTO_STOP,
                [int(stopped["stage_id"]), int(done),
                 int(elapsed)], []))
            for m in paid:
                r.send(MSG_RPC, m)
    # Settle a finished sweep before answering, so the client is
    # told about the rewards in the same breath as the new state.
    done = autorun_settle(r.state, now)
    r.send(MSG_RPC, stage_sync_msg(r.state))
    r.send(MSG_RPC, auto_sync_msg(r.state))
    for m in done:
        r.send(MSG_RPC, m)


@rpc(PLAYER_STAGE_SERVER, STAGE_REQ_GET_DROPS)
def stage_get_drops(r):
    stage_id = r.intargs[0] if r.intargs else 0
    drops = bt.stage_drop_preview(stage_id)
    log(f"    -> drop info for stage {stage_id}: {drops}")
    r.send(MSG_RPC, uint64_msg(
        PLAYER_STAGE, STAGE_RPLY_GET_DROPS, [stage_id],
        [json.dumps(drops, separators=(",", ":"))]))


@rpc(PLAYER_STAGE_SERVER, STAGE_REQ_EXECUTE, STAGE_REQ_NEWBIE)
def stage_execute(r):
    # Execute carries [stage_id, team]; the newbie variant sends no
    # args at all and always means the tutorial stage.
    #
    # **The team arg is 1-BASED and we were ignoring it**, so every
    # fight fielded formation 0 however the player had switched
    # teams. `RequestServerStageExecuteByAutoLoop` (0x180C5C8)
    # sends `loopData.teamID + 1`, and teamID is the 0-based
    # formation index -- hence the -1 here. Remembered in state so
    # the XP payout and a resumed battle use the same party.
    stage_id = r.intargs[0] if r.intargs else NEWBIE_STAGE_ID
    team_ix = (int(r.intargs[1]) - 1) if len(r.intargs) > 1 else 0
    team_ix = max(0, min(team_ix,
                         len(r.state.get("formations") or [0]) - 1))
    r.state["battle_team_index"] = team_ix
    # A daily-dungeon stage (_ap_type 2) costs one of item _ap_v1 --
    # the Training Gym Pass and friends. Charge it here, or every
    # run is free and the counter never moves.
    # "[Daily] Spend Stamina x500" counts the stamina a run WOULD
    # cost (the stage row's `_ap`). We never actually deduct stamina
    # -- the energy sync hands out 999 and ordinary runs are free --
    # so crediting the notional cost is the only way that mission can
    # move without changing the economy.
    srow = bt.dd.row("stage", stage_id) or {}
    # Which difficulty the AVG decisions of this run belong to.
    # Stages 1101/1201/1301 are the SAME scene ("Third Faction",
    # 1-1) at _difficulty 1/2/3 and share their AVG ids, so the scene
    # alone cannot tell them apart -- and a choice is permanent PER
    # DIFFICULTY, with three difficulties and three options meaning
    # one option each. The AVG sync request carries only the scene,
    # so the difficulty has to be remembered from the stage entry.
    r.state["avg_difficulty"] = int(srow.get("_difficulty") or 1)
    ap = int(srow.get("_ap") or 0)
    if ap and int(srow.get("_ap_type") or 0) != 2:
        ps.bump_quest_counter(r.state, ps.QUEST_CASE_SPEND_ITEM, ap,
                              case_v1=ps.STAMINA_ITEM_ID)
    cost = ps.stage_ap_cost(srow)
    if cost:
        iid, n = cost
        if ps.spend_item(r.state, iid, n):
            ps.save(r.state)
            log(f"    -> charged {n}x item {iid} to enter "
                f"stage {stage_id} (left {ps.item_count(r.state, iid)})")
            r.send(MSG_RPC, backpack_msg(
                84, [1],
                [ps.backpack_json(r.state, ps.BP_STORAGE_NORMAL)]))
        else:
            log(f"    -> stage {stage_id} entry REFUSED -- no "
                f"item {iid}")
    party = ps.battle_team(r.state, team_ix)
    log(f"    -> stage execute reply (stage {stage_id}, "
        f"team {team_ix + 1}: "
        f"{[e.get('uid') if isinstance(e, dict) else e for e in party]})")
    r.send(MSG_RPC, stage_execute_reply())
    r.cx.battle = bt.Battle(stage_id, party,
                           r.state.get("team_level", 1),
                           r.state.get("team_star"),
                           r.state.get("team_super_star", 0),
                           int(r.state.get("book_rank", 0)))
    # Persist immediately: a server restart between this and the
    # FIRST attack must still have something to resume, not just
    # ones after the player's first action.
    ps.save_battle(r.state, r.cx.battle)
    ps.save(r.state)
    log(f"    -> start battle: wave 1/{r.cx.battle.wave_max}, "
        f"units {sorted(r.cx.battle.units)}")
    r.send(MSG_RPC, start_battle_msg(r.cx.battle))


# ---- Gacha -----------------------------------------------------------------------------
@rpc(PLAYER_GACHA_SERVER, GACHA_REQ_DRAW_ROULETTE)
def gacha_draw_roulette(r):
    box_id = r.intargs[0] if r.intargs else 101
    ok, results, why, buckets = ps.roulette_draw(r.state, box_id)
    if ok:
        ps.save(r.state)
        log(f"    -> roulette {box_id} drew {results}")
        r.send(MSG_RPC, uint_msg(
            PLAYER_GACHA, GACHA_RPLY_ROULETTE_OK, [box_id],
            [json.dumps(results, separators=(",", ":")),
             json.dumps(ps.roulette_info(r.state, box_id),
                        separators=(",", ":"))]))
        # The winnings only exist client-side once we re-push the bucket they landed
        # in; the panel updates none of them by itself.
        #
        # This used to push currency and Normal storage UNCONDITIONALLY and nothing
        # else. That covers Diamond/Coin and the Scrolls, and misses the wheel's two
        # Stamina slots: item 5 is `_action 6`, which `grant_reward` routes to `energy`.
        # Both were granted and then invisible until the next login, which reads as the
        # wheel not paying out. The Summon Orbs (210/211, `_action 2`) were reported as
        # a third miss and are not one -- `_action 2` is in neither RUNE_ACTION_RANGE
        # (111..116) nor SOULFRAG_SLOT_INDEX (101..109), so they fall through to
        # `grant_item` and land in `backpack`, which was already pushed. Measured
        # across all twelve slots plus the bonus: 6 currency, 5 backpack, 2 energy.
        #
        # `roulette_draw` now reports which buckets it actually touched, so each sync
        # goes out exactly when it is needed -- and a slot added to ROULETTE_SLOTS
        # later cannot quietly reintroduce the same bug.
        if "currency" in buckets:
            r.send(MSG_RPC, sint_msg(0xBC8FDA7C, 512, [],
                                     [ps.currency_json(r.state)]))
        if "char" in buckets:
            # A cast, a Bunrei or a skill book lands in the ROSTER now (grant_reward
            # routes `_action 1` there); the Cast List only refetches on login, so
            # without this push the reward popup plays and nothing appears.
            r.send(MSG_RPC, uint_msg(0x771EA36E, 528, [1, 1],
                                     [ps.char_json(r.state)]))
        if "backpack" in buckets:
            r.send(MSG_RPC, backpack_msg(
                84, [1],
                [ps.backpack_json(r.state, ps.BP_STORAGE_NORMAL)]))
        if "equipment" in buckets:
            # No slot reaches this today; it is here so the mapping stays complete.
            # BACKPACK_CHANGE with the info rows, NOT an 84/BP_STORAGE_EQUIPMENT push:
            # the former is what every other bucket-aware sender uses (autorun_payout
            # and three more), and it carries the info rows the Starshards panel's
            # "Inventory n/999" reads.
            r.send(MSG_RPC, backpack_msg(
                BACKPACK_CHANGE, [0],
                [ps.backpacks_all_json(r.state, {ps.BP_STORAGE_EQUIPMENT}),
                 ps.backpack_info_json(r.state)]))
        if "energy" in buckets:
            # Same message the other bucket-aware senders use rather than a new one.
            r.send(MSG_RPC, uint_msg(0xAE487D79, 512, [], [ps.energy_json(r.state)]))
    else:
        log(f"    -> roulette {box_id} refused: {why}")
        r.send(MSG_RPC, uint_msg(
            PLAYER_GACHA, GACHA_RPLY_ROULETTE_FAIL,
            [box_id], []))


@rpc(PLAYER_GACHA_SERVER, GACHA_REQ_DRAW)
def gacha_draw(r):
    # A redraw box rolls for free and commits on RedrawSave.
    # TODO: the banner now offers four buttons (free daily / 600
    # diamonds / 1 scroll / 10 scrolls) but we still always roll 10
    # and charge scrolls in gacha_commit. Log the request so the
    # box id + draw type + cost category can be read off a real
    # press and the charge wired to the button actually used.
    # intargs = [boxId, drawIndex], drawIndex 1-based into that
    # box's cost_tbl -- so it names both the price AND whether this
    # is a single or a ten-pull.
    box_id = r.intargs[0] if r.intargs else ps.GACHA_BOX_ID
    draw_ix = r.intargs[1] if len(r.intargs) > 1 else 1
    cost_item, price, count = ps.gacha_cost_row(
        r.state, box_id, draw_ix)
    log(f"    -> gacha draw box {box_id} option {draw_ix}: "
        f"{count} pull(s) for {price}x item {cost_item}")
    if price == 0 and ps.gacha_free_available(r.state):
        ps.use_gacha_free(r.state)
        log("    -> that was the free daily pull")
    results = ps.gacha_draw(r.state, count,
                            cost=(cost_item, price),
                            box_id=box_id)
    # Only the tutorial box re-rolls. Every other banner has NO
    # commit command of its own -- RedrawBoxDoGetDraw (20) is
    # redraw-only -- so a regular pull has to be granted here or it
    # is displayed and then silently dropped.
    if not ps.gacha_is_redraw_box(box_id):
        kept = ps.gacha_commit(r.state)
        log(f"    -> gacha draw box {box_id} committed: {kept}")
    else:
        log(f"    -> gacha draw (pending): {results}")
    ps.save(r.state)
    r.send(MSG_RPC, uint_msg(
        PLAYER_GACHA, GACHA_RPLY_DRAW, [1, 0, 0, 0, 0],
        [ps.gacha_box_json(r.state, box_id),
         json.dumps(results, separators=(",", ":"))]))
    if not ps.gacha_is_redraw_box(box_id):
        # Push whatever the pull actually changed.
        if ps.gacha_is_soulmirror_box(box_id):
            # BACKPACK_CHANGE, not the bare storage sync: cmd 86
            # carries the item list only, so the Soulmirror panel's
            # "n/999" (GetBpFixCount -> the cmd-83 INFO rows) kept
            # the pre-pull figure until some later fuse/dismantle/
            # upgrade happened to resend the infos. 145 carries
            # both and raises BackpackEvent 1, the one an open
            # panel refreshes on.
            r.send(MSG_RPC, backpack_msg(
                BACKPACK_CHANGE, [0],
                [ps.backpacks_all_json(
                    r.state, {ps.BP_STORAGE_SOULFRAG}),
                 ps.backpack_info_json(r.state)]))
        else:
            r.send(MSG_RPC, uint_msg(
                PLAYER_CHAR, 528, [1, 1],
                [ps.char_json(r.state)]))
        r.send(MSG_RPC, backpack_msg(
            84, [1],
            [ps.backpack_json(r.state, ps.BP_STORAGE_NORMAL)]))
        r.send(MSG_RPC, sint_msg(0xBC8FDA7C, 512, [],
                               [ps.currency_json(r.state)]))


@rpc(PLAYER_GACHA_SERVER, GACHA_REQ_REDRAW_GET)
def gacha_redraw_get(r):
    # Collect!: commit the pending roll, charge it, count the pull.
    box_id = r.intargs[0] if r.intargs else ps.GACHA_BOX_ID
    kept = ps.gacha_commit(r.state)
    ps.save(r.state)
    log(f"    -> redraw commit (box {box_id}): kept {len(kept)}, "
        f"gacha count {r.state.get('gacha_count')}")
    # Push the updated collections BEFORE the reply. The 277 is
    # what sends the client back to the Goal panel, and although
    # PanelGoalQuest.OnQuestSynced does MarkUIDirty, a sync that
    # lands after the panel has already rebuilt is missed -- the
    # step only appeared after leaving and re-entering.
    r.send(MSG_RPC, uint_msg(PLAYER_CHAR, 528, [1, 1],
                           [ps.char_json(r.state)]))
    r.send(MSG_RPC, backpack_msg(84, [1],
                               [ps.backpack_json(r.state, 1)]))
    r.send(MSG_RPC, quest_sync_msg(r.state))
    r.send(MSG_RPC, uint_msg(PLAYER_GACHA,
                           GACHA_RPLY_REDRAW_GET, [box_id], []))
    # The gacha sync goes LAST. ReceiveRedrawBoxDoGetDraw looks the
    # box up via GachaBoxIDToIndex[box_id], so pushing a box list
    # that no longer contains it (the tutorial box is replaced by
    # the standing banners once gacha_count > 0) makes the 277
    # throw and Collect! silently do nothing. Sending it after also
    # refreshes PanelGacha's scroll label, which only redraws off
    # the gacha sync path (UpdateGachaToken).
    r.send(MSG_RPC, uint_msg(PLAYER_GACHA, 257, [1, 1],
                           [ps.gacha_json(r.state)]))


@rpc(PLAYER_GACHA_SERVER, GACHA_REQ_REDRAW_SAVE)
def gacha_redraw_save(r):
    box_id = r.intargs[0] if r.intargs else ps.GACHA_BOX_ID
    hist = r.state.get("gacha_pending") or []
    log(f"    -> redraw save-to-history (box {box_id})")
    r.send(MSG_RPC, uint_msg(
        PLAYER_GACHA, GACHA_RPLY_REDRAW_SAVE, [box_id],
        [json.dumps(hist, separators=(",", ":"))]))


# ---- Challenge -------------------------------------------------------------------------
@rpc(CHALLENGE_SERVER, CHALLENGE_REQ_SYNC)
def challenge_sync(r):
    # Guild Weekly home. SyncChallengeDataReply tests
    # `intargs.Count == 5 && strargs.Count == 1` and logs-and-
    # returns on anything else, so the counts are not advisory.
    # THIS is where the day's passes are granted: `challenge_sync_intargs` rolls the
    # record, and the roll tops item 22 back up to three. That ordering is the whole
    # problem the push below solves -- the client's bag snapshot arrives at LOGIN, and
    # the grant happens later, when the panel is opened. `PanelGuildWeekly.InitHome`
    # (0x15A5C74) then formats its "n / 3" from `PlayerBackpack.GetItemCount(22)` out
    # of that stale snapshot and renders 0 / 3 against a bag the server had already
    # refilled. Reported twice from a device: the fight started fine, the label lied.
    #
    # So push the bag with the panel data. Sending it BEFORE the 784 is deliberate:
    # InitHome runs off the sync reply, so the counts it reads have to already be in.
    ints = ps.challenge_sync_intargs(r.state)
    ps.save(r.state)
    log(f"    -> challenge sync: best {ints[1]}, "
        f"reset in {ints[3]}s, boss group "
        f"{ps.challenge_weekday()}, passes "
        f"{ps.item_count(r.state, ps.CHALLENGE_PASS_ITEM)}")
    r.send(MSG_RPC, backpack_msg(
        84, [1], [ps.backpack_json(r.state, ps.BP_STORAGE_NORMAL)]))
    r.send(MSG_RPC, sint_msg(
        CHALLENGE_CLIENT, CHALLENGE_RPLY_SYNC, ints,
        [ps.challenge_stages_json(r.state)]))
    # A day that ended while the account was away has already been
    # PAID by the rollover inside challenge_sync_intargs; 785 is
    # only the announcement. It is server-initiated with no request
    # of its own, so the panel opening is the natural moment: the
    # player is looking at the raid, and PanelItemMsg is loaded.
    #
    # ChallengeRewardGetReply wants EXACTLY 2 ints and 2 strings and
    # returns silently otherwise. It then shows the item popup twice
    # -- "Previous personal score: {0}" then "Previous Guild Score:
    # {0}" -- so this is the notice that the sweep happened.
    pending = ps.take_pending_settlement(r.state)
    if pending:
        p_ints, p_strs = pending
        ps.save(r.state)
        log(f"    -> challenge settlement announced: "
            f"personal {p_ints[0]}, guild {p_ints[1]}")
        r.send(MSG_RPC, sint_msg(
            CHALLENGE_CLIENT, ps.CHALLENGE_RPLY_REWARD_GET,
            p_ints, p_strs))


@rpc(CHALLENGE_SERVER, CHALLENGE_REQ_FIGHT)
def challenge_fight(r):
    # **intargs = [use_bc, mode]** -- the difficulty is [1], not
    # [0]. No stage id is sent; we re-derive it from the same
    # (weekday, difficulty) the client used, so the two agree by
    # construction rather than by trust.
    difficulty = r.intargs[1] if len(r.intargs) > 1 else 1
    stage_id, why = ps.start_challenge(r.state, difficulty)
    if not stage_id:
        log(f"    -> guild weekly REFUSED (difficulty "
            f"{difficulty}) -- {why}")
        # There is no error command in ChallengeRpcClientCmd, so there is nothing to
        # unblock: the panel never opened a waiting overlay for this, and a refused
        # Challenge tap simply does nothing on screen. Reported from a device
        # 2026-09-11 as "I'm hitting go and nothing is happening".
        #
        # RUNNING OUT IS NORMAL -- three a day is the rule, so every player reaches
        # this state every day, and the client must have had a way to say so. We can
        # only supply the inputs it reads. `_lbHomeChallengeTimes` is
        # `format(text 17001, backpack.GetItemCount(22), MaxChallengeTimes)`, so the
        # count comes from the BAG, and the bag is what was never re-pushed here: the
        # last pass leaving the stack makes `spend_item` DELETE the slot, so the row
        # for item 22 vanishes from `backpack_json` entirely. Push the bag as well as
        # the panel sync, so whatever the client does with an absent row it is at
        # least being told the truth at the moment of refusal.
        #
        # DECOMPILED, so this is no longer a guess. `PanelGuildWeekly.InitHome`
        # (0x15A5C74) is the ONLY consumer of the pass count, and all it does is:
        #
        #     Text        = CommonUtil.GetText(17001)
        #     ItemCount   = PlayerBackpack.GetItemCount(22)
        #     String.Format(Text, ItemCount, ConstantDefine.MaxChallengeTimes)
        #     UILabel.set_text(_lbHomeChallengeTimes, ...)
        #
        # It sets a LABEL. There is no `_btnHomeChallenge.isEnabled`, no
        # ShowConfirmMsg, and no gate -- and neither `OnChallengeClick` (0x15A7C5C)
        # nor `EnterGuildWeekly` (0x15A7B88) checks the count either: the first
        # resolves the stage and calls OpenPanelHelper unconditionally, the second
        # just saves the difficulty and fires the request.
        #
        # So the client has NO refusal UX for this panel and never had one. At zero
        # passes retail also left the button live, opened the prep panel, sent the
        # request and showed nothing -- the "0 / 3" label is the entire feedback the
        # game has. That makes the label the notification, and makes a stale label the
        # actual defect: this push is the remedy, not a consolation for lacking one.
        r.send(MSG_RPC, backpack_msg(
            84, [1], [ps.backpack_json(r.state, ps.BP_STORAGE_NORMAL)]))
        r.send(MSG_RPC, sint_msg(
            CHALLENGE_CLIENT, CHALLENGE_RPLY_SYNC,
            ps.challenge_sync_intargs(r.state),
            [ps.challenge_stages_json(r.state)]))
    else:
        # "[Weekly] Challenge the Guild Boss 7 times" (10042) and
        # its monthly twin. `_case_id` 2001 keys on the ENTRY ITEM
        # in `_case_v1` -- pass it, or the coin/gem rows that share
        # the case advance too.
        bumped = ps.bump_quest_counter(
            r.state, ps.QUEST_CASE_GUILD_BOSS,
            case_v1=ps.CHALLENGE_PASS_ITEM)
        if bumped:
            log(f"    -> guild boss quest counters {bumped}")
        # **The raid fields its OWN team, not the last one used.**
        # InitTeamIndex case 8 puts the Guild Weekly on a dedicated
        # saved team per weekday boss (`weekday + 9`), and the Edit
        # button on the Preparation panel edits exactly that one.
        # This used to read `battle_team_index`, which is set by the
        # ordinary stage-execute path -- so the raid fought with
        # whatever team the last CAMPAIGN stage used and editing the
        # raid team changed the panel and nothing else. Unlike a
        # stage execute, cmd 528 carries no team index, so we have to
        # derive the same number the client did.
        team_ix = ps.challenge_formation_index()
        team_ix = max(0, min(int(team_ix),
                             len(r.state.get("formations") or [0]) - 1))
        # Remembered so the XP payout and a resumed fight use the
        # same party, exactly as the stage path does.
        r.state["battle_team_index"] = team_ix
        party = ps.battle_team(r.state, team_ix)
        ps.save(r.state)
        log(f"    -> guild weekly: stage {stage_id} "
            f"(day {ps.challenge_weekday()}, difficulty "
            f"{difficulty}), passes left "
            f"{ps.item_count(r.state, ps.CHALLENGE_PASS_ITEM)}")
        # The pass just left the bag and the label reads it live.
        r.send(MSG_RPC, backpack_msg(
            84, [1],
            [ps.backpack_json(r.state, ps.BP_STORAGE_NORMAL)]))
        r.send(MSG_RPC, stage_execute_reply())
        r.cx.battle = bt.Battle(stage_id, party,
                               r.state.get("team_level", 1),
                               r.state.get("team_star"),
                               r.state.get("team_super_star", 0),
                               int(r.state.get("book_rank", 0)))
        ps.save_battle(r.state, r.cx.battle)
        ps.save(r.state)
        log(f"    -> start battle: wave 1/"
            f"{r.cx.battle.wave_max}, units "
            f"{sorted(r.cx.battle.units)}")
        r.send(MSG_RPC, start_battle_msg(r.cx.battle))


@rpc(CHALLENGE_SERVER, CHALLENGE_REQ_RANK_GUILD)
def challenge_rank_guild(r):
    # The leaderboard tab. A guild of one has one entry, and the
    # client fills in the name/portrait from the member list it
    # already has -- ChallengeRanking's only [JsonProperty] fields
    # are uid/rank/hs.
    r.send(MSG_RPC, sint_msg(
        CHALLENGE_CLIENT, CHALLENGE_RPLY_RANK_GUILD, [],
        [ps.challenge_rank_json(r.state)]))


# ---- Quest -----------------------------------------------------------------------------
@rpc(PLAYER_QUEST_SERVER, QUEST_REQ_COMPLETED)
def quest_completed(r):
    # intargs = the quest ids being claimed.
    rewards, new_chars = ps.complete_quests(r.state, r.intargs)
    ps.save(r.state)
    log(f"    -> quests claimed: {rewards}")
    # Claiming the last newbie quest ends the tutorial -> revert the
    # boosted starter casts to base and re-sync so the lobby matches.
    if ps.maybe_reset_tutorial_casts(r.state):
        ps.save(r.state)
        log("    -> tutorial complete: starter casts reset to base")
        r.send(MSG_RPC, uint_msg(0x771EA36E, 528, [1, 1],
                               [ps.char_json(r.state)]))
    # **A cast reward arrives through Char `create` (529), not the
    # reward popup.** receivedCreateChar (0x16992F0) deserialises
    # strargs[0] as Dictionary<uid, CharData>, AddChar's each one
    # into charDic and dispatches CharEvent 4 -- that is what both
    # grants the character and drives the single-pull reveal the
    # live game plays on claim. The quest reply (513) only ever
    # builds an ItemPopupInfo, so it cannot deliver a cast: its
    # CharDatas field is never set on that path.
    # Sent BEFORE the reward reply so the reveal leads and the item
    # popup follows, which is the order the footage shows.
    if new_chars:
        log(f"    -> cast reward: granted {new_chars}")
        r.send(MSG_RPC, uint_msg(
            PLAYER_CHAR, CHAR_RPLY_CREATE, [],
            [ps.char_create_json(r.state, new_chars)]))
    triples = [v for r in rewards for v in r]
    r.send(MSG_RPC, uint_msg(PLAYER_QUEST, QUEST_RPLY_REWARD,
                           triples, []))
    # A BUNDLE reward pays several things, and reply 513's triples
    # carry only the headline. The live claim popup shows every
    # line side by side (★4 Jacqueline AND Evolution Gem x1200), so
    # follow up with the drop-item popup that can list them all --
    # the same message the storefront bundles use.
    for _q, r.rid, _c in rewards:
        lines = ps.goods_payout_lines(
            r.state, (bt.dd.row("quest", _q) or {}).get("_item_id"))
        if len(lines) > 1:
            r.send(MSG_RPC, backpack_msg(
                BACKPACK_RPLY_DROP_ITEM, [],
                [json.dumps({str(i): c for i, c in lines},
                            separators=(",", ":"))]))
    r.send(MSG_RPC, quest_sync_msg(r.state))
    # The reward popup is display only and the client caches the bag
    # and the currencies from the login sync, so without these the
    # granted items exist ONLY server-side -- which is why the gacha
    # still read 0 scrolls right after the 1-1 goal paid out 10.
    # Count the bundle's LINES, not just its headline: a bundle
    # whose head is a cast would otherwise report "backpack" for a
    # payout that actually moved currency or energy.
    paid = [(iid, cnt) for _q, iid, cnt in rewards if iid and cnt]
    for _q, _rid, _c in rewards:
        paid += ps.goods_payout_lines(
            r.state, (bt.dd.row("quest", _q) or {}).get("_item_id"))
    buckets = {ps.item_bucket(iid) for iid, cnt in paid if iid and cnt}
    if "char" in buckets:
        # A cast, a Bunrei or a skill book lands in the ROSTER now (grant_reward
        # routes `_action 1` there); the Cast List only refetches on login, so
        # without this push the reward popup plays and nothing appears.
        r.send(MSG_RPC, uint_msg(0x771EA36E, 528, [1, 1], [ps.char_json(r.state)]))
    if "backpack" in buckets:
        r.send(MSG_RPC, backpack_msg(
            84, [1],
            [ps.backpack_json(r.state, ps.BP_STORAGE_NORMAL)]))
    if "currency" in buckets:
        r.send(MSG_RPC, sint_msg(0xBC8FDA7C, 512, [],
                               [ps.currency_json(r.state)]))
    if "energy" in buckets:
        r.send(MSG_RPC, uint_msg(0xAE487D79, 512, [],
                               [ps.energy_json(r.state)]))
    if "equipment" in buckets:
        # A goal that pays a starshard rolls a real instance into
        # storage 2; BACKPACK_CHANGE carries the list AND the info
        # rows the "Inventory n/999" counter reads.
        r.send(MSG_RPC, backpack_msg(
            BACKPACK_CHANGE, [0],
            [ps.backpacks_all_json(r.state,
                                   {ps.BP_STORAGE_EQUIPMENT}),
             ps.backpack_info_json(r.state)]))


# ---- Jsagent ---------------------------------------------------------------------------
@rpc(PLAYER_JSAGENT_SERVER, JSAGENT_ULTRA_TRANSCEND)
def jsagent_ultra_transcend(r):
    # Ultra Transcend, routed through PlayerJSAgent (the super-limit
    # UI is Puerts JS, so it never touches a CharRpc command).
    #   strargs[0] group = ["PlayerChar"]  (JS module)
    #   strargs[1] group = [target uid, ...duplicate material uids]
    module = r.strargs[0] if r.strargs else "PlayerChar"
    uids = list(r.strargs2 or [])
    tgt = uids[0] if uids else ""
    ok, used, lv, coins = ps.ultra_transcend(r.state, tgt, uids[1:])
    if ok:
        ps.save(r.state)
        e = r.state["roster"].get(tgt, {})
        log(f"    -> ultra transcend {tgt} -> super_limit "
            f"{e.get('super_limit')} (+{lv} lv, ate {len(used)} "
            f"dupes for {coins} coins)")
        # 545 shares receivedOneCharAndRemove, so one message both
        # updates the cast (super_limit rides in dbdata) and deletes
        # the consumed duplicates from charDic.
        r.send(MSG_RPC, uint_msg(
            PLAYER_CHAR, 545, [],
            [ps.char_data_json(r.state, tgt)] + used))
        r.send(MSG_RPC, sint_msg(0xBC8FDA7C, 512, [],
                               [ps.currency_json(r.state)]))
    else:
        log(f"    -> ultra transcend REFUSED tgt={tgt!r} "
            f"mats={uids[1:]} -- not rarity 5, not duplicates, "
            f"at cap, or not enough coins")
    # Echo back on the JSAgent client index so the JS side of the
    # panel stops waiting. PAYLOAD IS A GUESS: the listener lives in
    # Puerts JS which does not ship in the APK, so the shape cannot
    # be read -- mirroring the request (same module, same cmd, same
    # uid list) is the most defensible thing to send.
    r.send(MSG_RPC, jsagent_msg(JSAGENT_ULTRA_TRANSCEND, module,
                              [], uids))


# ---- Ofa -------------------------------------------------------------------------------
@rpc(OFA_SERVER, OFA_REQ_CONTENT)
def ofa_content(r):
    # Opening any OFA banner (`RequestServerOFAContent: <id>` in
    # logcat) asks for its content; unanswered, the bulletin panel
    # opens empty -- the black screen behind the roulette entry.
    # HandleSyncOFAContent, disassembled at 0x1960978:
    #   intargs[0] = the OFAID, echoed back. It also flips that
    #     banner's Status to 2 in Static/EventBannerDic.
    #   strargs[0] = a SHOP ID as a decimal string -- Int32.Parse'd,
    #     then PlayerShop.ShopDic is given an empty ShopData if it has
    #     no entry for it. The `oneforall` row's `_shop_cond` is that
    #     id, and it is **0** for the roulette entry (200019).
    #   strargs[1] = REQUIRED (it indexes [1] before checking) and is
    #     the goods-bought dict; the empty string is special-cased to
    #     mean "clear it", which is what we want.
    # Send EXACTLY two strargs: counts of 3 and >=4 take extra
    # branches that consume strargs[2] and beyond.
    ofa_id = r.intargs[0] if r.intargs else 0
    shop_id = ps.ofa_shop_cond(ofa_id)
    log(f"    -> OFA content for {ofa_id} (shop {shop_id})")
    r.send(MSG_RPC, uint_msg(
        OFA_CLIENT, OFA_RPLY_CONTENT, [ofa_id],
        [str(shop_id), ""]))


# ---- Session ---------------------------------------------------------------------------
@rpc(PLAYER_SESSION_SERVER, SESSION_HEARTBEAT_REQUEST)
def session_heartbeat_request(r):
    r.send(MSG_RPC, heartbeat_reply(r.rid))



def recv_exact(conn, n):
    buf = b""
    while len(buf) < n:
        d = conn.recv(n - len(buf))
        if not d:
            return None
        buf += d
    return buf


# How long a fight may go without the client saying anything before we say so. The
# client asks for something every few seconds when a battle is healthy -- StartTurn,
# Judge, Attack -- so 25 s of nothing is already far outside normal play, and well
# inside a player's patience for "it has stopped".
BATTLE_STALL_SECS = 25


def check_battle_stall(cx, now=None):
    """Say so, loudly and with the state, when a live fight stops asking for anything.

    THE SOCKET IS NOT THE SIGNAL. `conn.settimeout(120)` catches a dead connection, and
    this failure is not one: the heartbeat (cmd 16) and the chat poll (cmd 339) keep
    arriving every ten seconds while the battle FSM is wedged, so the session looks
    perfectly healthy and the server simply waits. Every battle hang this project has
    had -- the DoT soft-lock, the unreported wave-clear kill, the two-Attack freeze --
    presented exactly like this and was found by a human saying "it stopped", with the
    log showing nothing at all. This is the line that should have been in the log.

    Driven from the inbound frame loop rather than a timer thread: the heartbeat gives
    us a tick every few seconds for free, and a thread would need its own locking around
    a Battle that this thread mutates.

    Warns ONCE per silence -- `battle_stalled` clears when the client speaks again -- so
    a player who puts the phone down does not fill the log.
    """
    battle = cx.battle
    if battle is None:
        cx.battle_seen, cx.battle_stalled = None, False
        return
    if cx.battle_seen is None:
        # A fight that has just been created and has not had a single battle RPC yet.
        # Clock it from here rather than from the three places that build a Battle, so
        # the case where the client loads the scene and then never asks for anything --
        # a dead load coroutine, a missing bundle -- is caught too.
        cx.battle_seen = time.time()
        return
    now = time.time() if now is None else now
    quiet = now - cx.battle_seen
    if quiet < BATTLE_STALL_SECS:
        cx.battle_stalled = False
        return
    if cx.battle_stalled:
        return
    cx.battle_stalled = True
    actor = battle.acting_unit()
    alive = {o: u.hp for o, u in battle.units.items() if u.alive}
    log(f"    !! BATTLE STALL: no battle RPC for {quiet:.0f}s while the fight is live. "
        f"The client is not asking for anything and we are not sending anything -- "
        f"this is what a wedged client FSM looks like from here. Soft-lock signature.")
    # The ONE pair that may legally share a reply is WaveBegin + StartTurn: both are
    # populated from the same `battle_cmd_json()`, so the second write is idempotent in
    # content. Flagging that would cry wolf on the reply that opens every wave.
    pushes = sorted(c for c in cx.battle_sent if c in POPULATES_BATTLE_CMD)
    collided = len(pushes) > 1 and pushes != [bt.CMD_WAVE_BEGIN, bt.CMD_START_TURN]
    log(f"       last reply we sent: {list(cx.battle_sent)}"
        + ("  <-- TWO PUSHES INTO _battleCmd, the second overwrote the first; "
           "see POPULATES_BATTLE_CMD" if collided else ""))
    log(f"       stage {battle.stage_id} wave {battle.wave}/{battle.wave_max} "
        f"round {battle.round} turn_open={battle.turn_open} auto={battle.auto}")
    log(f"       acting={actor.order if actor else None} order={battle.turn_order} "
        f"alive={alive}")
    log(f"       queued out-of-band rows: {battle._pending_dot_deaths}")


def handle(conn, addr):
    log(f"[+] CONNECT from {addr}")
    c2s, s2c = RC4(KEY_C2S), RC4(KEY_S2C)
    state, cx = None, Conn()        # cx.battle was the local `cx.battle` -- see Conn
    last_rpc = None                 # (index, cmd, intargs, strargs) most recently parsed
    conn.settimeout(120)
    # Announce the connection before login: an editor asking "is anyone playing?" must
    # see a client that has connected but not yet sent its LOGIN, or it would happily
    # write the account out from under a session that is one frame from loading it.
    session = {"player_id": None, "addr": f"{addr[0]}:{addr[1]}", "since": time.time()}
    with _sessions_lock:
        _sessions[id(session)] = session
        _publish_sessions_locked()

    # The inspector releases held messages from its HTTP thread, so `send` can be
    # called from two threads. RC4 is a stateful keystream per direction: concurrent
    # writes would interleave keystream bytes and corrupt the connection irrecoverably.
    send_lock = threading.Lock()

    def send(mtype, body):
        # A backpack push whose cmd replays or carries the info rows goes out behind a
        # fresh cmd 83, or SyncdBackpackDatas later restores the login-era counts --
        # see BP_INFO_REFRESH_CMDS.
        if (getattr(body, "cmd", None) in BP_INFO_REFRESH_CMDS
                and getattr(_bp_ctx, "state", None) is not None):
            send(mtype, backpack_info_msg(_bp_ctx.state))
        frame = make_header(mtype, len(body)) + body
        with send_lock:
            conn.sendall(s2c.crypt(frame))
        log_frame(">", mtype, body)

    try:
        while True:
            raw = recv_exact(conn, HDR_LEN)
            if raw is None:
                log(f"[-] {addr} closed by peer")
                return
            hdr = c2s.crypt(raw)
            chk, mtype = hdr[0], hdr[1]
            size = int.from_bytes(hdr[2:6], "big")
            if chk != chksum(mtype, size):
                log(f"[!] BAD CHECKSUM hdr={hdr.hex()} type={mtype} size={size} "
                    f"(expected {chksum(mtype, size):#04x}) -- stream desync, "
                    f"check KeyC2S")
                return
            body = c2s.crypt(recv_exact(conn, size)) if size else b""
            log_frame("<", mtype, body)

            # EVERY frame ticks the battle watchdog, including the heartbeat and the
            # chat poll. Those are the only things still arriving when a fight wedges,
            # which is exactly why they are the right clock for noticing it.
            check_battle_stall(cx)

            msg = pb_parse(body)
            if mtype == MSG_LOGIN:
                lg = pb_parse(msg[11][0]) if 11 in msg else {}
                user = lg.get(1, [b""])[0].decode("utf-8", "replace")
                jd = lg.get(3, [b""])[0].decode("utf-8", "replace")
                log(f"    LOGIN username={user!r} json_data={jd!r}")
                # username is the titan token "titan_token_<player_id>"
                pid = user.rsplit("_", 1)[-1] or "1000001"
                session["player_id"] = pid
                with _sessions_lock:
                    _publish_sessions_locked()
                state = ps.load(pid)
                # THE NEWEST LOGIN OWNS THE ACCOUNT. A reconnect opens a new connection
                # while the old thread may still be alive, holding its own copy of this
                # same dict -- and its next save would overwrite everything this
                # session does. Mark the predecessor so its saves raise instead (see
                # player_state.core.supersede). Loaded from disk AFTER the old session's
                # last completed write, so nothing it already saved is lost.
                with _sessions_lock:
                    old = _live_states.get(pid)
                    if old is not None and old is not state:
                        ps.core.supersede(old)
                        log(f"    -> superseding an earlier live session for {pid}; "
                            f"its further saves will be refused")
                    _live_states[pid] = state
                # backpack_msg reads this to prefix its cmd-83 info refresh.
                _bp_ctx.state = state
                # Case-4 goals name a single stage, and the chains walk the player past
                # it -- once ST-6 unlocks, the GO button will not offer ST-5 again. Fold
                # already-cleared stages in at login so the answer follows the state
                # rather than the order things happened in.
                # One-time: strip rating bits the old evaluator claimed but never
                # paid, so those conditions can still be earned (see the function).
                remasked = ps.migrate_rating_masks(state)
                if remasked:
                    ps.save(state)
                    log(f"    -> rating masks migrated on {remasked} stage(s)")
                # Starshards rolled before the pool was scoped to the piece's own
                # bonus group carry rows from anywhere in the table -- row 907 is
                # CRI 9990, i.e. a displayed **CRI+999.0%**. Those pieces are already
                # on disk and equipped, so fixing the roll is not enough; swap the
                # impossible rows for same-attribute ones from the right group.
                # 999,999 diamonds and a permanently-full stamina bar were the whole
                # of the "rewards do not increase" report: the grants landed, they were
                # just invisible against the seed. Bring old accounts onto the real
                # starting balances (backs the file up first -- it lowers a value).
                rebalanced = ps.migrate_starting_balances(state)
                if rebalanced:
                    ps.save(state)
                    log(f"    -> starting balances migrated: {rebalanced}")
                repaired = ps.repair_equipment_rolls(state)
                if repaired:
                    ps.save(state)
                    log(f"    -> repaired out-of-group bonus rows on {repaired} piece(s)")
                healed = ps.reconcile_stage_quests(state)
                if healed:
                    ps.save(state)
                    log(f"    -> stage-clear quests reconciled: {healed}")
                # Daily/weekly/monthly missions are once-per-account unless something
                # re-arms them; do it before the Daily Login credit below so the fresh
                # window is the one that gets the tick.
                rearmed = ps.reset_periodic_missions(state)
                if rearmed:
                    ps.save(state)
                    log(f"    -> missions re-armed for the new window: {rearmed}")
                if ps.bump_mission_login(state):
                    ps.save(state)
                    log("    -> mission credit: Daily Login")
                if ps.expire_roulette_day(state):
                    ps.save(state)
                    log("    -> roulette daily spins reset")
                # The login-bonus ladder only ever moves because the server moved it --
                # the client has no claim RPC (see player_state.advance_login_bonus), so
                # this has to happen before the mail list and the bonus sync are built.
                for day, item, count in ps.advance_login_bonus(state):
                    ps.save(state)
                    log(f"    -> login bonus day {day}: mailed item {item} x{count}")
                # Catch accounts that finished the tutorial in a prior session (or before
                # this reset existed): fold them to base before the login sync is built.
                if ps.maybe_reset_tutorial_casts(state):
                    ps.save(state)
                log(f"    state loaded for player {pid} from {ps.path_for(pid)}")
                # Rebuild a saved in-progress battle so it can actually answer
                # REQ_RECONNECT (which needs a live Battle to replay), not just
                # advertise reconnectCase=1 in the sync reply. A save that no longer
                # reconstructs (a stage pulled from design data, say) drops itself
                # rather than crashing the login -- an offer to resume that then
                # throws on acceptance is worse than no offer at all.
                saved = ps.saved_battle(state)
                if saved:
                    try:
                        cx.battle = bt.restore_battle(saved)
                        log(f"    -> resumed in-progress battle: stage "
                            f"{cx.battle.stage_id}, wave "
                            f"{cx.battle.wave}/{cx.battle.wave_max}")
                    except Exception:                             # noqa: BLE001
                        log("    -> saved battle could not be restored, dropping it")
                        ps.clear_battle(state)
                        ps.save(state)
                # TITAN_LOGIN_FAIL=<errno> replies failure instead -- a probe to prove
                # the client really parses our S2C stream (it should surface the errno).
                fail = os.environ.get("TITAN_LOGIN_FAIL")
                if fail:
                    send(MSG_LOGIN, login_reply(False, int(fail)))
                else:
                    send(MSG_LOGIN, login_reply(True, 0))
                    # The client sits idle after LoginReply -- it needs the session
                    # NotifyLoggedIn push to leave the title screen.
                    time.sleep(0.2)
                    send(MSG_RPC, notify_logged_in())
            elif mtype == MSG_RPC:
                for raw_rpc in msg.get(31, []):
                    index, cmd, rid, intargs, strargs, strargs2 = parse_rpc(raw_rpc)
                    # Remembered for the crash log below: a handler that raises drops
                    # the whole connection, and the traceback alone does not say WHICH
                    # command was being answered.
                    last_rpc = (index, cmd, intargs, strargs)
                    log(f"    RPC index={index:#010x} cmd={cmd} id={rid} "
                        f"int={intargs} str={strargs}")
                    handler = HANDLERS.get((index, cmd))
                    if handler is not None:
                        # Registered subsystems answer from the table (see HANDLERS);
                        # everything below is the chain they are being lifted out of.
                        handler(Rpc(state, session, cx, send, index, cmd, rid,
                                    intargs, strargs, strargs2))
                    elif (index == bt.BATTLE_SERVER_INDEX and cx.battle
                          and cmd != bt.REQ_BATTLE_SYNC):
                        # Watchdog bookkeeping: the client just spoke, and whatever we
                        # answer is what it will be chewing on if it never speaks again.
                        cx.battle_seen, cx.battle_stalled = time.time(), False
                        bodies = list(battle_replies(cx.battle, cmd, intargs,
                                                     strargs, state, ps.uid(state)))
                        cx.battle_sent = tuple(getattr(b, "cmd", None) for b in bodies)
                        # The inspector, when ARMED, takes ownership of the reply and
                        # releases it on a step. It never blocks this thread -- the
                        # heartbeat shares this socket and the client times out on its
                        # own if we stop reading. Disarmed, this is a no-op and the
                        # battle path is byte-for-byte unchanged.
                        if binspect.intercept(bodies, send, cx.battle,
                                              {"cmd": cmd, "intargs": list(intargs),
                                               "strargs": list(strargs),
                                               "player": ps.uid(state)}):
                            log(f"    -> battle reply HELD by inspector "
                                f"({len(bodies)} msg)")
                        else:
                            for body in bodies:
                                send(MSG_RPC, body)
                        # Persist after EVERY battle RPC (attacks, wave transitions,
                        # auto-toggle, ...) so a killed/restarted server always has
                        # something to resume -- except the cmds that mean the fight
                        # is genuinely OVER (won/lost, retreated, or the player just
                        # declined the "rejoin?" prompt), which must drop the
                        # snapshot rather than re-save a finished battle as live.
                        declined_reconnect = (cmd == bt.REQ_RECONNECT
                                             and not (intargs and intargs[0] == 1))
                        if state:
                            if cmd in (bt.REQ_BATTLE_END, bt.REQ_RETREAT) \
                                    or declined_reconnect:
                                # Mark it, not just clear it: RPCs still arrive AFTER
                                # the fight is over and the else-branch below would
                                # re-save the corpse as live. A Starshard Temple clear
                                # does exactly that -- 505 ends the fight, then the
                                # player's shard pick (508) lands afterwards, and the
                                # finished battle went straight back into the save.
                                # Every restart then offered to "Continue the Fight",
                                # and accepting replayed a fight already won.
                                if cx.battle is not None:
                                    cx.battle.finished = True
                                ps.clear_battle(state)
                            elif getattr(cx.battle, "finished", False):
                                pass          # never re-save a finished fight
                            else:
                                ps.save_battle(state, cx.battle)
                            ps.save(state)
                    elif state and (index, cmd) in build_sync_replies(state):
                        # Rebuild per request rather than caching at login: the payloads
                        # are rendered from `state`, so a table built once at login goes
                        # stale the moment anything changes. That is what made the gacha
                        # screen fall back to the tutorial box on re-entry even though
                        # gacha_count had already advanced.
                        name, msgs = build_sync_replies(state)[(index, cmd)]
                        log(f"    -> sync sequence for {name} ({len(msgs)} msgs)")
                        for body in msgs:
                            send(MSG_RPC, body)
                        # cin_day is a one-shot: it both plays the check-in animation and
                        # is the gate that re-opens the panel, so it has to be retired the
                        # moment the sync carrying it has been sent -- otherwise the login
                        # bonus pops up again on every panel switch. Cleared HERE rather
                        # than inside login_bonus_json because build_sync_replies runs for
                        # EVERY request, which would burn the flag before it was sent.
                        if ((index, cmd) == (PLAYER_LOGINBONUS_SERVER,
                                             LOGINBONUS_REQ_SYNC)
                                and state.get("login_checkin_day")):
                            state.pop("login_checkin_day", None)
                            ps.save(state)
                    elif (index, cmd) in FIRE_AND_FORGET:
                        log(f"    (ack {FIRE_AND_FORGET[(index, cmd)]}"
                            f" -- no reply cmd exists)")
                    else:
                        log(f"    (no handler for index={index:#010x} cmd={cmd})")
            else:
                log(f"    (unhandled message type {mtype}: {msg})")
    except socket.timeout:
        log(f"[t] {addr} idle timeout")
    except Exception as e:
        # Full traceback, not just the type -- a handler crash drops the socket
        # ("connection interrupted" on the client), and the one-line form gave no
        # way to see WHERE (e.g. which int(None) in which subsystem handler).
        #
        # The command being answered is named too. Before this, finding it meant
        # decoding the preceding `[<] body=` hex line by hand -- and with frame bodies
        # no longer logged by default (see LOG_BODIES) there is no hex line to decode.
        # This is deliberately NOT a per-command catch-and-continue: an unanswered
        # request freezes the client behind PanelWaitingBlock until it is killed, which
        # is worse than the reconnect a dropped socket costs.
        import traceback
        where = ""
        if last_rpc is not None:
            index, cmd, intargs, strargs = last_rpc
            where = (f"\n    while handling index={index:#010x} cmd={cmd} "
                     f"int={intargs} str={strargs}")
        log(f"[!] {addr} {type(e).__name__}: {e}{where}\n" + traceback.format_exc())
    finally:
        with _sessions_lock:
            _sessions.pop(id(session), None)
            # Only the CURRENT owner clears the slot: a superseded thread exiting must
            # not remove the newer session's entry. Either way, forget our own dict's
            # id now that nothing will write it again.
            pid = session.get("player_id")
            if pid is not None and _live_states.get(pid) is state:
                _live_states.pop(pid, None)
            ps.core.release(state)
            _publish_sessions_locked()
        conn.close()


# The listening socket, so an embedding host (the Android app) can stop us. Closing
# it is what breaks accept() out of its loop -- there is no other exit.
_listener = None

# Live client connections, so the save editor can refuse to write an account that is
# currently being played. **This is not cosmetic.** `handle` loads the account ONCE at
# login and keeps it in a local for the life of the connection, saving it back on every
# change -- so an edit written to disk underneath a logged-in player is silently undone
# by their next in-game action. Keyed by connection identity, since a player can only
# meaningfully have one, but a reconnect can briefly overlap the old one.
_sessions = {}
_sessions_lock = threading.Lock()

# The account dict each player id is CURRENTLY being played from, so a second login for
# the same player can retire the first. Kept apart from `_sessions` because that one is
# published to disk as JSON for the save editor, and a whole account does not belong in
# it. Same lock.
_live_states = {}


def live_sessions():
    """[{player_id, addr, since}] for every currently-connected client."""
    with _sessions_lock:
        return [dict(v) for v in _sessions.values()]


# Where the registry is ALSO published, for readers in another process. In the Android
# host app the editor and this server share one interpreter and the dict above is
# enough; on a desktop they are two `python3` invocations, and an in-memory check there
# would silently pass and let an edit land under a live session -- the exact failure the
# guard exists to prevent. The pid is recorded so a reader can tell a real session from
# one left behind by a crash.
def _sessions_file():
    return os.path.join(ps.core.STATE_DIR, ".live_sessions.json")


def _publish_sessions_locked():
    try:
        os.makedirs(ps.core.STATE_DIR, exist_ok=True)
        path = _sessions_file()
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"pid": os.getpid(),
                       "sessions": [dict(v) for v in _sessions.values()]}, f)
        os.replace(tmp, path)
    except Exception:
        pass                    # advisory only; never take the server down over it


# Where to listen. This socket has NO authentication: the login "password" is never
# read, and `titan_token_<pid>` selects which account to load, so anything that can reach
# the port can load and mutate any account by number. On a desktop the AVD reaches the
# host as 10.0.2.2, so all interfaces is required there and is the default. The phone
# passes 127.0.0.1 -- the game runs on the same device and its design pack points at
# loopback (docs/GAME_SERVER.md), and the phone sits on networks its owner does not
# control. SEVENSINS_BIND overrides either, for the one case that wants a phone to host
# for a second device.
DEFAULT_BIND = "0.0.0.0"


def main(port=None, host=None):
    global _listener
    host = os.environ.get("SEVENSINS_BIND") or host or DEFAULT_BIND
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((host, port or PORT))
    srv.listen(8)
    _listener = srv
    log(f"[*] TitanStack server listening on {host}:{port or PORT}")
    # The inspector starts DISARMED: intercept() returns immediately and the battle path
    # is unchanged until someone arms it from the UI. Loopback only -- it can rewrite
    # live battle traffic.
    binspect.set_rebuilder(battle_msg)
    try:
        binspect.serve_background()
        log("[*] battle inspector on http://127.0.0.1:8098 (disarmed)")
    except OSError as exc:
        log(f"[*] battle inspector not started: {exc}")
    try:
        while True:
            conn, addr = srv.accept()
            threading.Thread(target=handle, args=(conn, addr), daemon=True).start()
    except OSError:
        log("[*] TitanStack listener closed")
    finally:
        _listener = None


def shutdown():
    """Close the listener; a blocked accept() then raises OSError and main() returns."""
    srv = _listener
    if srv is not None:
        try:
            srv.close()
        except OSError:
            pass


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""The tutorial's forced target has to stand where the client draws its "Tap!" bubble.

The client only accepts a tap on order "103" (AttackState.CheckForceTutorial), and the
bubble sits over the top-back enemy seat. With `index = slot` the lead mob stood in the
middle seat instead, so tapping the highlighted enemy did nothing. See
Battle._seat_tutorial_target.

Asserts the relation, not just the constant: the bubble's seat is the enemy seat
furthest up-screen among those the wave uses, read from the formation row the client
is served (screen_y grows with world x, so that is the smallest x).

Run against the pre-fix tree, the first two checks fail.
"""
import ast
import os
import sys
import tempfile

os.environ["SEVENSINS_ACCOUNTS"] = tempfile.mkdtemp(prefix="sevensins-tutseat-test-")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import battle as bt                                     # noqa: E402
import design_data as dd                                # noqa: E402
import player_state as ps                               # noqa: E402

_fail = 0


def check(name, cond, detail=""):
    global _fail
    if cond:
        print(f"  [PASS] {name}")
    else:
        _fail += 1
        print(f"  [FAIL] {name}   {detail}")


def enemies(b):
    return {o: u for o, u in b.units.items() if u.team == bt.TEAM_ENEMY}


def main():
    team = ps.battle_team(ps.load("tutorial-seat"))
    b = bt.Battle(bt.TUTORIAL_STAGE_ID, team, 1, None, 0, 0)
    foes = enemies(b)
    lead = foes[str(b.enemy_order_base)]
    seats = sorted(u.index for u in foes.values())

    formation = ast.literal_eval(dd.row("text", 499)["_text"])["enemy"]
    top_back = min(seats, key=lambda i: formation[i][0])
    check("the forced target is order 103", lead.order == "103", lead.order)
    check("it stands in the top-back seat, under the bubble",
          lead.index == top_back == bt.TUTORIAL_TARGET_SEAT,
          f"lead seat {lead.index}, top-back {top_back}")
    check("no two enemies share a seat", len(set(seats)) == len(seats), str(seats))
    check("the wave still fills the same seats", seats == list(range(len(seats))),
          str(seats))

    b.advance_wave()
    later = enemies(b)
    check("later waves keep index = slot",
          all(u.index == int(o) - b.enemy_order_base for o, u in later.items()),
          str({o: u.index for o, u in later.items()}))

    other = bt.Battle(11, team, 1, None, 0, 0)
    check("other stages keep index = slot",
          all(u.index == int(o) - other.enemy_order_base
              for o, u in enemies(other).items()))
    return _fail


if __name__ == "__main__":
    sys.exit(1 if main() else 0)

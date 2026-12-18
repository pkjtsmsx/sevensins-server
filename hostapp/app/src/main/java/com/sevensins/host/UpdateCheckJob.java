package com.sevensins.host;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.job.JobInfo;
import android.app.job.JobParameters;
import android.app.job.JobScheduler;
import android.app.job.JobService;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.os.Build;

/**
 * Background "is there a newer server build?" check, and the notification that says so.
 *
 * A plain JobScheduler periodic job rather than a timer in ServerService: the service
 * only lives while the server is running, and the person who most needs telling is the
 * one who has not opened the app in a while. It only LOOKS (UpdateManager.newerHash);
 * nothing is downloaded or applied without the user tapping through MainActivity.
 */
public class UpdateCheckJob extends JobService {
    private static final int JOB_ID = 1;
    private static final int NOTE_ID = 2;          // ServerService's ongoing one is 1
    private static final String CHANNEL = "sevensins-updates";
    /** How often to look. Android treats this as a floor, not a schedule -- it batches
     * jobs and stretches the gap in Doze, so "about twice a day" is the honest reading. */
    private static final long PERIOD_MS = 12 * 60 * 60 * 1000L;

    /** Idempotent: a job already pending is left alone, so opening the app does not
     * keep pushing the next check another PERIOD_MS into the future. */
    static void schedule(Context ctx) {
        if (!UpdateManager.channelConfigured()) return;
        JobScheduler js = ctx.getSystemService(JobScheduler.class);
        if (js.getPendingJob(JOB_ID) != null) return;
        // A reminder must never take the app down with it: this ran in onCreate and a
        // SecurityException here (ACCESS_NETWORK_STATE missing, Android 14+) crashed the
        // 16 Dec build on every launch. The popup in onResume still covers a failure.
        try {
            js.schedule(new JobInfo.Builder(JOB_ID, new ComponentName(ctx, UpdateCheckJob.class))
                    .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY)  // needs ACCESS_NETWORK_STATE
                    .setPeriodic(PERIOD_MS)
                    .setPersisted(true)    // survives a reboot; needs RECEIVE_BOOT_COMPLETED
                    .build());
        } catch (RuntimeException e) {
            android.util.Log.w("UpdateCheckJob", "could not schedule update check", e);
        }
    }

    @Override
    public boolean onStartJob(JobParameters params) {
        new Thread(() -> {
            showOrClear(this, UpdateManager.newerHash(this));
            jobFinished(params, false);
        }, "update-check-job").start();
        return true;
    }

    @Override
    public boolean onStopJob(JobParameters params) {
        return false;                      // the next period will look again
    }

    /** Posts the "update available" notification for `hash`, or removes it when null. */
    static void showOrClear(Context ctx, String hash) {
        NotificationManager nm = ctx.getSystemService(NotificationManager.class);
        if (hash == null) {
            nm.cancel(NOTE_ID);
            return;
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O
                && nm.getNotificationChannel(CHANNEL) == null) {
            nm.createNotificationChannel(new NotificationChannel(
                    CHANNEL, "Server updates", NotificationManager.IMPORTANCE_DEFAULT));
        }
        PendingIntent open = PendingIntent.getActivity(
                ctx, 0, new Intent(ctx, MainActivity.class), PendingIntent.FLAG_IMMUTABLE);
        Notification.Builder b = Build.VERSION.SDK_INT >= Build.VERSION_CODES.O
                ? new Notification.Builder(ctx, CHANNEL)
                : new Notification.Builder(ctx);
        // Silently dropped if the user denied POST_NOTIFICATIONS; the popup on opening
        // the app is the fallback.
        nm.notify(NOTE_ID, b.setContentTitle("Seven Sins Host update available")
                .setContentText("A newer server build is out. Tap to update.")
                // Our own glyph (a 7 with an up-arrow), not a stock one: stat_sys_download
                // is animated and reads as "downloading right now", and the sync arrows
                // read as the system doing something. Nothing is until the user says so.
                .setSmallIcon(R.drawable.ic_update_available)
                .setContentIntent(open)
                .setAutoCancel(true)
                .build());
    }
}

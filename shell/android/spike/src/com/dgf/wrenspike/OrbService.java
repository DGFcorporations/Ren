package com.dgf.wrenspike;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.Service;
import android.content.Intent;
import android.graphics.Color;
import android.graphics.PixelFormat;
import android.graphics.drawable.GradientDrawable;
import android.os.IBinder;
import android.os.PowerManager;
import android.view.Gravity;
import android.view.WindowManager;
import android.widget.TextView;
import android.widget.Toast;

public class OrbService extends Service {
    private WindowManager wm;
    private TextView orb;
    private PowerManager.WakeLock wakeLock;

    @Override
    public void onCreate() {
        super.onCreate();
        NotificationChannel ch = new NotificationChannel("wren", "Wren", NotificationManager.IMPORTANCE_LOW);
        getSystemService(NotificationManager.class).createNotificationChannel(ch);
        Notification n = new Notification.Builder(this, "wren").setContentTitle("Wren orb active").setSmallIcon(android.R.drawable.ic_btn_speak_now).build();
        startForeground(1, n);
        PowerManager pm = (PowerManager) getSystemService(POWER_SERVICE);
        wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "wren:spike");
        wakeLock.acquire();

        wm = (WindowManager) getSystemService(WINDOW_SERVICE);
        orb = new TextView(this);
        orb.setText("W");
        orb.setTextColor(Color.WHITE);
        orb.setGravity(Gravity.CENTER);
        GradientDrawable bg = new GradientDrawable();
        bg.setShape(GradientDrawable.OVAL);
        bg.setColor(0xFF0E7490);
        int size = (int) (56 * getResources().getDisplayMetrics().density);
        orb.setBackground(bg);
        WindowManager.LayoutParams lp = new WindowManager.LayoutParams(
            size, size,
            WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY,
            WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE,
            PixelFormat.TRANSLUCENT);
        lp.gravity = Gravity.TOP | Gravity.END;
        lp.x = 24; lp.y = 200;
        orb.setOnClickListener(v -> Toast.makeText(this, "orb alive — voice transport hooks here", Toast.LENGTH_SHORT).show());
        wm.addView(orb, lp);
    }

    @Override
    public void onDestroy() {
        if (orb != null) wm.removeView(orb);
        if (wakeLock != null && wakeLock.isHeld()) wakeLock.release();
        super.onDestroy();
    }

    @Override
    public IBinder onBind(Intent intent) { return null; }
}

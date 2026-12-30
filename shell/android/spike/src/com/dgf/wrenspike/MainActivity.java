package com.dgf.wrenspike;

import android.app.Activity;
import android.content.Intent;
import android.net.Uri;
import android.os.Bundle;
import android.provider.Settings;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.TextView;

public class MainActivity extends Activity {
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        LinearLayout layout = new LinearLayout(this);
        layout.setOrientation(LinearLayout.VERTICAL);
        int pad = (int) (24 * getResources().getDisplayMetrics().density);
        layout.setPadding(pad, pad, pad, pad);
        TextView status = new TextView(this);
        status.setText("Wren spike: overlay=" + Settings.canDrawOverlays(this));
        Button grant = new Button(this);
        grant.setText("grant overlay permission");
        grant.setOnClickListener(v -> startActivity(new Intent(
            Settings.ACTION_MANAGE_OVERLAY_PERMISSION,
            Uri.parse("package:" + getPackageName()))));
        Button start = new Button(this);
        start.setText("start orb service");
        start.setOnClickListener(v -> {
            startForegroundService(new Intent(this, OrbService.class));
            status.setText("Wren spike: service started — leave the app, orb should persist");
        });
        Button stop = new Button(this);
        stop.setText("stop orb service");
        stop.setOnClickListener(v -> stopService(new Intent(this, OrbService.class)));
        layout.addView(status); layout.addView(grant); layout.addView(start); layout.addView(stop);
        setContentView(layout);
    }
}

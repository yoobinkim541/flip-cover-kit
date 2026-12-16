package io.github.flipcoverkit.island;

import android.app.ActivityOptions;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.pm.ServiceInfo;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.graphics.BitmapShader;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.Matrix;
import android.graphics.Paint;
import android.graphics.PixelFormat;
import android.graphics.RectF;
import android.graphics.Shader;
import android.graphics.Typeface;
import android.hardware.display.DisplayManager;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;
import android.os.SystemClock;
import android.view.Display;
import android.view.Gravity;
import android.view.View;
import android.view.WindowManager;

import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.time.LocalTime;
import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;

/**
 * 커버 화면(display 1) 위쪽 띠의 카메라와 시스템 버튼 사이에 작은 아일랜드를 띄운다.
 * 대시보드가 화면에 없을 때만 보이고, 음악이 재생 중이면 앨범 원판이 돌고 아니면 시각을 보여 준다. 경고가 있으면 빨간 점.
 * 누르면 대시보드(WebAPK, 서버 설정 dashboard_package)를 커버 화면에 다시 연다. 상태는 대시보드 서버 /api/island에서 1초마다 읽는다.
 */
public class IslandService extends Service {
    static final int COVER_DISPLAY = 1;
    static final String ISLAND_URL = "http://127.0.0.1:8070/api/island";
    // 커버 화면 논리 좌표(px). 카메라 오른쪽 끝 x=369, 최근 앱 버튼 왼쪽 끝 x=453, 띠 높이 66.
    // 띠 안의 터치는 시스템 버튼 창이 모두 가져가므로, 캡슐을 띠 아래로 26px 늘어뜨려 그 부분을 누르게 한다.
    static final int X = 375, Y = 7, W = 72, H = 85, STRIP = 66;
    // 대시보드가 보일 때(시스템 버튼이 숨은 전체 화면)는 카메라 오른쪽 띠 전체에 화면 이름·시각을 그린다. 터치는 통과시킨다.
    static final int BAR_X = 372, BAR_W = 748 - BAR_X;
    static final int FLAGS = WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE | WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN
            | WindowManager.LayoutParams.FLAG_LAYOUT_NO_LIMITS;

    private final Handler main = new Handler(Looper.getMainLooper());
    private ScheduledExecutorService io;
    private WindowManager windows;
    private IslandView view;
    private WindowManager.LayoutParams params;
    private String artUrl = "";
    private volatile String dashboardPackage = "";
    private Display cover;

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        NotificationManager notifications = getSystemService(NotificationManager.class);
        notifications.createNotificationChannel(new NotificationChannel("island", "아일랜드", NotificationManager.IMPORTANCE_MIN));
        Notification notification = new Notification.Builder(this, "island")
                .setSmallIcon(android.R.drawable.ic_media_play)
                .setContentTitle("커버 화면 아일랜드")
                .build();
        startForeground(1, notification, ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE);
        if (view == null) attach();
        return START_STICKY;
    }

    private void attach() {
        cover = getSystemService(DisplayManager.class).getDisplay(COVER_DISPLAY);
        if (cover == null) {
            stopSelf();
            return;
        }
        Context context = createWindowContext(cover, WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY, null);
        windows = context.getSystemService(WindowManager.class);
        view = new IslandView(context);
        view.setVisibility(View.GONE);
        view.setOnClickListener(v -> openDashboard());
        params = new WindowManager.LayoutParams(W, H, WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY, FLAGS, PixelFormat.TRANSLUCENT);
        params.gravity = Gravity.TOP | Gravity.START;
        params.x = X;
        params.y = Y;
        params.layoutInDisplayCutoutMode = WindowManager.LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_ALWAYS;
        // 기본값은 시스템 바(커버 화면은 위쪽 버튼 띠)를 피해 아래로 밀어낸다. 띠 안에 두려고 끈다.
        params.setFitInsetsTypes(0);
        params.setFitInsetsSides(0);
        params.setTitle("Flip5Island");
        windows.addView(view, params);
        io = Executors.newSingleThreadScheduledExecutor();
        io.scheduleWithFixedDelay(this::poll, 0, 1, TimeUnit.SECONDS);
    }

    /** 작은 아일랜드(누르면 대시보드)와 띠 막대(터치 통과) 사이에서 창 크기·위치를 바꾼다. */
    private void place(boolean bar) {
        int w = bar ? BAR_W : W, h = bar ? STRIP : H, x = bar ? BAR_X : X, y = bar ? 0 : Y;
        int flags = bar ? FLAGS | WindowManager.LayoutParams.FLAG_NOT_TOUCHABLE : FLAGS;
        if (params.width == w && params.height == h && params.x == x && params.y == y && params.flags == flags) return;
        params.width = w;
        params.height = h;
        params.x = x;
        params.y = y;
        params.flags = flags;
        windows.updateViewLayout(view, params);
    }

    private void poll() {
        // 커버 화면이 꺼져 있으면(밤·펼친 상태) 묻지 않는다. 서버가 그때마다 adb로 재생 정보를 읽지 않게.
        if (cover.getState() != Display.STATE_ON) {
            main.post(() -> view.update(false, false, false, "", false, 0, false, null));
            return;
        }
        try {
            JSONObject state = new JSONObject(new String(get(ISLAND_URL, 3000), "UTF-8"));
            boolean dim = state.optBoolean("dim");
            boolean show = state.optBoolean("show");
            boolean bar = state.optBoolean("bar");
            String who = state.optString("who", "");
            dashboardPackage = state.optString("dashboard_package", "");
            boolean playing = state.optBoolean("playing");
            int alerts = state.optInt("alerts");
            String art = state.optString("art", "");
            Bitmap bitmap = null;
            boolean newArt = !art.equals(artUrl);
            if (newArt && art.startsWith("https://")) {
                try {   // 표지를 못 받아도 아일랜드는 기본 원판으로 보인다(같은 곡이면 다시 받지 않는다)
                    byte[] bytes = get(art.replace("600x600bb", "100x100bb"), 8000);
                    bitmap = BitmapFactory.decodeByteArray(bytes, 0, bytes.length);
                } catch (Exception ignored) {
                    bitmap = null;
                }
            }
            final Bitmap loaded = bitmap;
            if (newArt) artUrl = art;
            main.post(() -> {
                place(bar);
                view.update(show || bar, bar, dim, who, playing, alerts, newArt, loaded);
            });
        } catch (Exception e) {
            // 대시보드 서버가 없으면 아일랜드를 숨긴다(대시보드도 안 보이는 상태)
            main.post(() -> view.update(false, false, false, "", false, 0, false, null));
        }
    }

    private static byte[] get(String address, int timeout) throws Exception {
        HttpURLConnection connection = (HttpURLConnection) new URL(address).openConnection();
        connection.setConnectTimeout(timeout);
        connection.setReadTimeout(timeout);
        try (InputStream in = connection.getInputStream(); ByteArrayOutputStream out = new ByteArrayOutputStream()) {
            byte[] buffer = new byte[8192];
            for (int n; (n = in.read(buffer)) > 0; ) out.write(buffer, 0, n);
            return out.toByteArray();
        } finally {
            connection.disconnect();
        }
    }

    private void openDashboard() {
        if (dashboardPackage.isEmpty()) return;
        Intent launch = getPackageManager().getLaunchIntentForPackage(dashboardPackage);
        if (launch == null) return;
        launch.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
        ActivityOptions options = ActivityOptions.makeBasic().setLaunchDisplayId(COVER_DISPLAY);
        startActivity(launch, options.toBundle());
    }

    @Override
    public void onDestroy() {
        if (io != null) io.shutdownNow();
        if (view != null) windows.removeView(view);
        super.onDestroy();
    }

    /** 알약 모양 아일랜드. 재생 중이면 앨범 원판(33⅓rpm), 아니면 시:분. 경고가 있으면 오른쪽 위 빨간 점. */
    static class IslandView extends View {
        private final Paint pill = new Paint(Paint.ANTI_ALIAS_FLAG);
        private final Paint disc = new Paint(Paint.ANTI_ALIAS_FLAG);
        private final Paint groove = new Paint(Paint.ANTI_ALIAS_FLAG);
        private final Paint hole = new Paint(Paint.ANTI_ALIAS_FLAG);
        private final Paint clock = new Paint(Paint.ANTI_ALIAS_FLAG);
        private final Paint dot = new Paint(Paint.ANTI_ALIAS_FLAG);
        private final Paint hint = new Paint(Paint.ANTI_ALIAS_FLAG);
        private final Paint title = new Paint(Paint.ANTI_ALIAS_FLAG);
        private final Paint big = new Paint(Paint.ANTI_ALIAS_FLAG);
        private boolean bar;
        private String who = "";
        private final Matrix matrix = new Matrix();
        private final RectF bounds = new RectF();
        private Bitmap art;
        private boolean playing;
        private int alerts;
        private float angle;
        private long lastFrame;

        IslandView(Context context) {
            super(context);
            pill.setColor(Color.rgb(24, 24, 24));
            groove.setStyle(Paint.Style.STROKE);
            groove.setStrokeWidth(1.5f);
            groove.setColor(Color.argb(70, 0, 0, 0));
            hole.setColor(Color.BLACK);
            clock.setColor(Color.rgb(242, 242, 242));
            clock.setTextAlign(Paint.Align.CENTER);
            clock.setTextSize(25);
            clock.setTypeface(Typeface.create("sans-serif-condensed", Typeface.BOLD));
            dot.setColor(Color.rgb(229, 72, 77));
            hint.setColor(Color.rgb(110, 110, 110));
            title.setColor(Color.rgb(242, 242, 242));
            title.setTypeface(Typeface.create("sans-serif", Typeface.NORMAL));
            big.setColor(Color.rgb(242, 242, 242));
            big.setTextAlign(Paint.Align.RIGHT);
            big.setTextSize(46);
            big.setTypeface(Typeface.create("sans-serif-condensed", Typeface.BOLD));
        }

        void update(boolean show, boolean bar, boolean dim, String who, boolean playing, int alerts, boolean newArt, Bitmap bitmap) {
            setVisibility(show ? VISIBLE : GONE);
            setAlpha(dim ? 0.45f : 1f);   // 대시보드의 "어둡게"와 같은 정도
            this.bar = bar;
            this.who = who;
            if (newArt) {
                art = bitmap;
                disc.setShader(bitmap == null ? null : new BitmapShader(bitmap, Shader.TileMode.CLAMP, Shader.TileMode.CLAMP));
                disc.setColor(Color.rgb(40, 40, 40));
            }
            boolean started = playing && !this.playing;
            this.playing = playing;
            this.alerts = alerts;
            if (started) lastFrame = SystemClock.uptimeMillis();
            invalidate();
        }

        @Override
        protected void onDraw(Canvas canvas) {
            float w = getWidth(), h = getHeight();
            LocalTime t = LocalTime.now();
            String time = String.format("%02d:%02d", t.getHour(), t.getMinute());
            if (bar) {
                // 대시보드 제목 줄: 왼쪽 화면 이름(넘치면 글자를 줄인다), 오른쪽 시각.
                // 경고 점은 페이지가 띠 바로 아래에 그린다(띠는 터치를 받을 수 없어서 누를 수 있는 쪽에 둔다).
                // 번인 방지: 대시보드 판처럼 몇 분마다 글자를 몇 px 옮긴다.
                canvas.translate(((t.getMinute() / 3) % 5 - 2) * 3, 0);
                float baseline = h / 2 - (big.descent() + big.ascent()) / 2;
                float clockLeft = w - 12 - big.measureText(time);
                canvas.drawText(time, w - 12, baseline, big);
                // 왼쪽은 카메라 구멍의 둥근 모서리에 글자 첫머리가 걸리지 않게 26px 띄운다
                float left = 26, room = clockLeft - 20 - left;
                float size = 32;
                title.setTextSize(size);
                while (title.measureText(who) > room && size > 20) title.setTextSize(size -= 1);
                canvas.drawText(who, left, h / 2 - (title.descent() + title.ascent()) / 2, title);
                return;
            }
            bounds.set(0, 0, w, h);
            canvas.drawRoundRect(bounds, w / 2, w / 2, pill);
            // 원판·시각은 띠 안(창 위쪽 STRIP - Y px)에, 띠 아래로 내려온 부분에는 누를 자리를 알리는 짧은 막대
            float top = IslandService.STRIP - IslandService.Y;
            canvas.drawRoundRect(w / 2 - 12, top + 9, w / 2 + 12, top + 12, 2, 2, hint);
            if (playing) {
                long now = SystemClock.uptimeMillis();
                angle = (angle + (now - lastFrame) * 0.1125f) % 360;   // 대시보드 턴테이블과 같이 한 바퀴 3.2초
                lastFrame = now;
                float r = top / 2 - 4, cx = w / 2, cy = top / 2 + 2;
                if (art != null) {
                    matrix.reset();
                    float scale = 2 * r / Math.min(art.getWidth(), art.getHeight());
                    matrix.setScale(scale, scale);
                    matrix.postTranslate(cx - art.getWidth() * scale / 2, cy - art.getHeight() * scale / 2);
                    matrix.postRotate(angle, cx, cy);
                    disc.getShader().setLocalMatrix(matrix);
                }
                canvas.drawCircle(cx, cy, r, disc);
                for (float g = r * 0.45f; g < r; g += 4) canvas.drawCircle(cx, cy, g, groove);
                canvas.drawCircle(cx, cy, 3, hole);
                postInvalidateOnAnimation();
            } else {
                canvas.drawText(time, w / 2, top / 2 + 2 - (clock.descent() + clock.ascent()) / 2, clock);
            }
            if (alerts > 0) canvas.drawCircle(w - 9, 9, 5, dot);
        }
    }
}

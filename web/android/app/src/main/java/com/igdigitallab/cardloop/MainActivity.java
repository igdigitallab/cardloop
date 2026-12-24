package com.igdigitallab.cardloop;

import android.Manifest;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.graphics.Bitmap;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Message;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Toast;
import androidx.activity.OnBackPressedCallback;
import androidx.core.app.ActivityCompat;
import androidx.core.content.ContextCompat;
import com.getcapacitor.Bridge;
import com.getcapacitor.BridgeActivity;
import com.getcapacitor.BridgeWebChromeClient;
import com.getcapacitor.BridgeWebViewClient;
import org.json.JSONObject;

public class MainActivity extends BridgeActivity {
    private static final int NOTIFICATION_PERMISSION_REQUEST_CODE = 1;
    /** Back at the app boundary asks for confirmation inside this window instead of exiting. */
    private static final long EXIT_CONFIRM_WINDOW_MS = 2500;

    private long lastBackAt = 0L;
    /** An intent that arrived before the cockpit finished loading, replayed once it has. */
    private String pendingIntentJs = null;
    private boolean pageReady = false;
    private boolean pageFailed = false;
    /** True while onCreate runs: BridgeActivity.load() replays the launch intent through onNewIntent. */
    private boolean creating = true;
    /** The queued intent is this link: only the cockpit it belongs to may receive it. */
    private Uri pendingLink = null;

    // Android 13+ requires this runtime permission before the app (or its WebView, via the
    // web Notification/Push APIs) can post anything to the system tray. A bare WebView never
    // triggers the OS prompt on its own, so request it once up front.
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        creating = false;
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU
                && ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS)
                        != PackageManager.PERMISSION_GRANTED) {
            ActivityCompat.requestPermissions(
                    this,
                    new String[] {Manifest.permission.POST_NOTIFICATIONS},
                    NOTIFICATION_PERMISSION_REQUEST_CODE);
        }
        wireExternalLinks();
        wireBackNavigation();
        // Recreated by the system (process reclaimed, then the icon tapped): the intent it hands back
        // is the one already handled, not a new tap.
        if (savedInstanceState == null) routeIntent(getIntent());
    }

    /** A share or a launcher shortcut can arrive while the app is already running. */
    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        // Not a new tap but BridgeActivity.load() replaying the launch intent: onCreate decides about
        // that one, or an app the system had reclaimed would reopen its last link from the icon.
        if (creating) return;
        setIntent(intent);
        routeIntent(intent);
    }

    /**
     * Back should walk out of the UI before it walks out of the app.
     *
     * Every dismissible layer in the cockpit (modal, lightbox, mobile drawer, the tab you came
     * from) owns one history entry — see useBackDismiss — so `canGoBack()` is the single
     * question worth asking: if the WebView has somewhere to go, Back belongs to the web app.
     * Only at the true boundary do we leave, and then not on the first press: the operator's
     * complaint was that one stray Back threw them out of a live session.
     */
    private void wireBackNavigation() {
        getOnBackPressedDispatcher().addCallback(this, new OnBackPressedCallback(true) {
            @Override
            public void handleOnBackPressed() {
                Bridge bridge = getBridge();
                WebView webView = bridge != null ? bridge.getWebView() : null;
                if (webView != null && webView.canGoBack()) {
                    webView.goBack();
                    return;
                }
                long now = System.currentTimeMillis();
                if (now - lastBackAt < EXIT_CONFIRM_WINDOW_MS) {
                    finish();
                    return;
                }
                lastBackAt = now;
                Toast.makeText(MainActivity.this, "Press back again to leave Cardloop",
                        Toast.LENGTH_SHORT).show();
            }
        });
    }

    /**
     * Hand a share, a launcher shortcut or a link to the web app as a `cops:intent` event.
     *
     * This is the part a PWA cannot do: appear in the Android share sheet and in the
     * long-press menu on the launcher icon. The payload is queued when it arrives before the
     * cockpit is on screen (cold start from the share sheet is exactly that case) and replayed
     * from onPageFinished.
     *
     * A link is an event too, not a loadUrl(): reloading would drop the open cockpit, and on a
     * cold start it would race the shell's own redirect to the instance.
     */
    private void routeIntent(Intent intent) {
        if (intent == null) return;
        // Reopened from the recents list: Android replays the original intent, the operator did not.
        if ((intent.getFlags() & Intent.FLAG_ACTIVITY_LAUNCHED_FROM_HISTORY) != 0) return;
        String kind = null;
        String value = null;

        if (Intent.ACTION_SEND.equals(intent.getAction())) {
            String text = intent.getStringExtra(Intent.EXTRA_TEXT);
            String subject = intent.getStringExtra(Intent.EXTRA_SUBJECT);
            if (text != null && !text.isEmpty()) {
                kind = "share";
                value = (subject != null && !subject.isEmpty() && !text.contains(subject))
                        ? subject + "\n" + text
                        : text;
            }
        } else if (Intent.ACTION_VIEW.equals(intent.getAction()) && intent.getData() != null) {
            Uri link = intent.getData();
            if (ExternalLinks.isCockpitLink(link.getScheme(), link.getHost(), BuildConfig.LINK_HOST)) {
                kind = "link";
                value = link.toString();
            }
        } else if (intent.hasExtra("cops_shortcut")) {
            kind = "shortcut";
            value = intent.getStringExtra("cops_shortcut");
        }
        if (kind == null || value == null) return;

        try {
            JSONObject detail = new JSONObject();
            detail.put("kind", kind);
            detail.put("value", value);
            String js = "window.dispatchEvent(new CustomEvent('cops:intent',{detail:"
                    + detail.toString() + "}))";
            pendingLink = kind.equals("link") ? intent.getData() : null;
            pendingIntentJs = js;
            if (pageReady) deliverPending(webView(), 0);
        } catch (Exception ignored) {
            // A malformed share is not worth crashing the app over.
        }
    }

    private WebView webView() {
        Bridge bridge = getBridge();
        return bridge != null ? bridge.getWebView() : null;
    }

    /**
     * Send the queued intent to the page on screen. A link goes only to the host it names: on any
     * other page (an identity provider's sign-in, an instance saved under another address) the event
     * would vanish, so there the link becomes the address itself and survives as part of it.
     */
    private void deliverPending(WebView view, long delayMs) {
        if (view == null || pendingIntentJs == null) return;
        String js = pendingIntentJs;
        Uri link = pendingLink;
        pendingIntentJs = null;
        pendingLink = null;
        String current = view.getUrl();
        if (link != null && (current == null || !link.getHost().equalsIgnoreCase(Uri.parse(current).getHost()))) {
            view.loadUrl(link.toString());
            return;
        }
        view.postDelayed(() -> view.evaluateJavascript(js, null), delayMs);
    }

    /**
     * Keep the app on the cockpit and give everything else to the phone.
     *
     * Capacitor already opens off-origin URLs externally — but only for hosts outside
     * `server.allowNavigation`, and ours is `['*']` because the instance URL is chosen at
     * runtime and cannot be listed at build time. So the whitelist that lets the WebView
     * reach the operator's own server also swallowed every link an agent ever pasted. The
     * three hooks below re-draw that line at "the origin currently loaded", which is the
     * only definition that survives a runtime-chosen server.
     */
    private void wireExternalLinks() {
        Bridge bridge = this.getBridge();
        if (bridge == null) return;
        WebView webView = bridge.getWebView();
        if (webView == null) return;

        // 1. Ordinary clicks. Both the bridge's reference and the WebView's must be replaced:
        //    the bridge hands its own client to the WebView during load(), and keeps using
        //    the field afterwards.
        BridgeWebViewClient client = new CardloopWebViewClient(bridge);
        bridge.setWebViewClient(client);
        webView.setWebViewClient(client);

        // 2. target=_blank and window.open — without multiple-window support the WebView
        //    silently drops them, which is why the chat's 📎 download link did nothing at all.
        webView.getSettings().setSupportMultipleWindows(true);
        webView.setWebChromeClient(new CardloopWebChromeClient(bridge));

        // 3. Anything the server sends as an attachment.
        webView.setDownloadListener((url, userAgent, contentDisposition, mimeType, contentLength) ->
                ExternalLinks.enqueueDownload(this, webView, url, userAgent, contentDisposition, mimeType));
    }

    private class CardloopWebViewClient extends BridgeWebViewClient {
        CardloopWebViewClient(Bridge bridge) {
            super(bridge);
        }

        @Override
        public void onPageStarted(WebView view, String url, Bitmap favicon) {
            super.onPageStarted(view, url, favicon);
            pageReady = false;       // a reload or "Change server": nobody listens until it is done
            pageFailed = false;
        }

        @Override
        public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
            super.onReceivedError(view, request, error);
            if (request.isForMainFrame()) pageFailed = true;
        }

        @Override
        public void onPageFinished(WebView view, String url) {
            super.onPageFinished(view, url);
            // The shell page finishes first on a cold start and redirects at once, and an error page
            // finishes too: an event sent to either is lost, so the queue waits for the cockpit.
            if (pageFailed || ExternalLinks.isShellUrl(url)) return;
            pageReady = true;
            // The listeners live in React components; give the tree a tick to mount.
            deliverPending(view, 400);
        }

        @Override
        public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
            Uri url = request.getUrl();
            String scheme = url.getScheme();

            // Sub-frames are page content, not navigation — an ad iframe is not a link click.
            if (!request.isForMainFrame() || scheme == null) {
                return super.shouldOverrideUrlLoading(view, request);
            }
            // Deep links (tg:, mailto:, market:, intent:) are for their apps, always.
            if (!scheme.equals("http") && !scheme.equals("https")) {
                return ExternalLinks.openExternally(MainActivity.this, url)
                        || super.shouldOverrideUrlLoading(view, request);
            }
            // Our own instance stays in the app.
            if (ExternalLinks.isInstanceUrl(view, url)) {
                return super.shouldOverrideUrlLoading(view, request);
            }
            // No user gesture = the app navigating itself. This is the ServerSetup redirect
            // from the bundled shell onto the operator's instance (location.replace), and
            // ejecting THAT to a browser would leave the app permanently on a blank shell.
            if (!request.hasGesture()) {
                return super.shouldOverrideUrlLoading(view, request);
            }
            return ExternalLinks.openExternally(MainActivity.this, url);
        }
    }

    private class CardloopWebChromeClient extends BridgeWebChromeClient {
        CardloopWebChromeClient(Bridge bridge) {
            super(bridge);
        }

        @Override
        public boolean onCreateWindow(WebView view, boolean isDialog, boolean isUserGesture, Message resultMsg) {
            // The destination is not passed in — the documented way to learn it is to let a
            // throwaway WebView receive the navigation and report the URL it was handed.
            WebView probe = new WebView(view.getContext());
            probe.setWebViewClient(new WebViewClient() {
                @Override
                public boolean shouldOverrideUrlLoading(WebView probeView, WebResourceRequest request) {
                    ExternalLinks.handlePopup(MainActivity.this, view, request.getUrl());
                    probeView.destroy();
                    return true;
                }
            });
            ((WebView.WebViewTransport) resultMsg.obj).setWebView(probe);
            resultMsg.sendToTarget();
            return true;
        }
    }
}

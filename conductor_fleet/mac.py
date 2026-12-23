"""Native Mac window, standard menu, and menu-bar icon for the packaged application."""
import time
from pathlib import Path
from urllib.parse import urlsplit


def present(url, owner):
    import AppKit as A
    import Foundation as F
    import WebKit as W
    import objc

    # Resolve WebKit before defining the delegate so PyObjC loads its
    # completion-handler metadata for NSObject.
    browser_class = W.WKWebView

    class ConductorWindowDelegate(F.NSObject):
        done = False
        loaded = False
        failed = False
        window = None
        statusItem = None

        def showConductor_(self, _sender):
            self.window.makeKeyAndOrderFront_(None)
            A.NSApplication.sharedApplication().activateIgnoringOtherApps_(True)

        @objc.typedSelector(b"Q@:@")
        def applicationShouldTerminate_(self, sender):
            self.done = True
            return A.NSTerminateCancel

        def windowWillClose_(self, note):
            self.done = True

        def webView_decidePolicyForNavigationAction_decisionHandler_(self, view, action, respond):
            requested = action.request().URL().absoluteString() or ""
            # Hash changes stay within the same private document.
            if str(requested).partition("#")[0] == url:
                respond(W.WKNavigationActionPolicyAllow)
            else:
                respond(W.WKNavigationActionPolicyCancel)

        def webView_didFinishNavigation_(self, view, navigation):
            self.loaded = True

        def webView_didFailNavigation_withError_(self, view, navigation, error):
            self.failed = True

        def webView_didFailProvisionalNavigation_withError_(self, view, navigation, error):
            self.failed = True

    policy = ConductorWindowDelegate.webView_decidePolicyForNavigationAction_decisionHandler_
    if "callable" not in policy.__metadata__()["arguments"][4]:
        raise RuntimeError("WebKit navigation callback unavailable")
    if urlsplit(url).hostname != "127.0.0.1":
        raise ValueError("Invalid desktop URL")
    app = A.NSApplication.sharedApplication()
    smoke = getattr(owner, "smoke", False)
    app.setActivationPolicy_(A.NSApplicationActivationPolicyAccessory if smoke else
                             A.NSApplicationActivationPolicyRegular)
    delegate = ConductorWindowDelegate.alloc().init()
    app.setDelegate_(delegate)
    menu = A.NSMenu.alloc().init()
    for heading, actions in (
            ("Conductor", [("Hide Conductor", "hide:", "h"), ("Quit Conductor", "terminate:", "q")]),
            ("Edit", [("Undo", "undo:", "z"), ("Redo", "redo:", "Z"), ("Cut", "cut:", "x"),
                      ("Copy", "copy:", "c"), ("Paste", "paste:", "v"), ("Select All", "selectAll:", "a")]),
            ("Window", [("Minimize", "performMiniaturize:", "m"), ("Zoom", "performZoom:", ""),
                        ("Close", "performClose:", "w")])):
        slot = A.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(heading, None, "")
        menu.addItem_(slot)
        submenu = A.NSMenu.alloc().initWithTitle_(heading)
        slot.setSubmenu_(submenu)
        for label, method, key in actions:
            submenu.addItemWithTitle_action_keyEquivalent_(label, method, key)
        if heading == "Window":
            app.setWindowsMenu_(submenu)
    app.setMainMenu_(menu)
    app.finishLaunching()
    bounds = A.NSScreen.mainScreen().visibleFrame()
    frame = A.NSMakeRect(0, 0, min(1410, bounds.size.width*.94), min(965, bounds.size.height*.93))
    options = (A.NSWindowStyleMaskTitled | A.NSWindowStyleMaskClosable |
               A.NSWindowStyleMaskMiniaturizable | A.NSWindowStyleMaskResizable)
    window = A.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(frame, options,
                                                                           A.NSBackingStoreBuffered, False)
    window.setTitle_("Conductor Client" if getattr(owner, "client", False) else "Conductor")
    window.setReleasedWhenClosed_(False)
    window.setContentMinSize_(A.NSMakeSize(420, 480))
    window.setDelegate_(delegate)
    window.setFrameAutosaveName_("Conductor Fleet" if not smoke else "Conductor Smoke")
    window.setAppearance_(A.NSAppearance.appearanceNamed_(A.NSAppearanceNameDarkAqua))
    window.setBackgroundColor_(A.NSColor.colorWithRed_green_blue_alpha_(.045, .08, .11, 1))
    settings = W.WKWebViewConfiguration.alloc().init()
    settings.setWebsiteDataStore_(W.WKWebsiteDataStore.nonPersistentDataStore())
    web = browser_class.alloc().initWithFrame_configuration_(frame, settings)
    web.setNavigationDelegate_(delegate)
    window.setContentView_(web)
    window.center()
    if not smoke:
        window.makeKeyAndOrderFront_(None)
        app.activateIgnoringOtherApps_(True)
        delegate.window = window
        # The delegate keeps the item. Without that reference it can be collected.
        delegate.statusItem = menu_status(A, delegate)
    web.loadRequest_(F.NSURLRequest.requestWithURL_(F.NSURL.URLWithString_(url)))
    start = time.monotonic()
    try:
        while not delegate.done:
            with objc.autorelease_pool():
                event = app.nextEventMatchingMask_untilDate_inMode_dequeue_(
                    A.NSEventMaskAny, F.NSDate.dateWithTimeIntervalSinceNow_(.12), F.NSDefaultRunLoopMode, True)
                if event:
                    app.sendEvent_(event)
                app.updateWindows()
                if delegate.failed:
                    raise RuntimeError("The local window could not load")
                if smoke:
                    if delegate.loaded and getattr(owner, "read_state", False):
                        print("Conductor window loaded and read local state", flush=True)
                        break
                    if time.monotonic()-start > 30:
                        raise RuntimeError("The local window did not request a fleet reading")
    finally:
        web.stopLoading()
        if delegate.statusItem is not None:
            A.NSStatusBar.systemStatusBar().removeStatusItem_(delegate.statusItem)
            delegate.statusItem = None
        window.orderOut_(None)
        window.setDelegate_(None)
        app.setDelegate_(None)


def menu_status(appkit, delegate):
    """Keep a template icon in the menu bar. A missing file leaves the Dock app unchanged."""
    path = Path(__file__).resolve().parent / "web" / "menubar.png"
    image = appkit.NSImage.alloc().initWithContentsOfFile_(str(path))
    if image is None:
        return None
    image.setSize_(appkit.NSMakeSize(18, 18))
    image.setTemplate_(True)
    item = appkit.NSStatusBar.systemStatusBar().statusItemWithLength_(appkit.NSSquareStatusItemLength)
    button = item.button()
    button.setImage_(image)
    button.setToolTip_("Conductor")
    button.setAccessibilityLabel_("Conductor")
    menu = appkit.NSMenu.alloc().init()
    show = menu.addItemWithTitle_action_keyEquivalent_("Show Conductor", "showConductor:", "")
    show.setTarget_(delegate)
    menu.addItem_(appkit.NSMenuItem.separatorItem())
    menu.addItemWithTitle_action_keyEquivalent_("Quit Conductor", "terminate:", "")
    item.setMenu_(menu)
    return item

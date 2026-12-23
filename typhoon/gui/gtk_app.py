"""Native GNOME frontend for Typhoon using GTK 4 and Libadwaita."""

from datetime import datetime
import json
import threading

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango  # noqa: E402

from .backend import (  # noqa: E402
    ACDevice,
    ACState,
    BackendError,
    HomeKitBridgeState,
    format_degrees,
    generate_qr_matrix,
    mode_title,
    run_backend,
    state_matches,
)
from .desktop import APP_ID, BREEZE_ICON, detect_desktop  # noqa: E402

MODES = [
    ("auto", "Auto"),
    ("cool", "Cool"),
    ("dry", "Dry"),
    ("heat", "Heat"),
    ("fan", "Fan"),
]
FANS = [
    ("auto", "Auto"),
    ("low", "Low"),
    ("medium", "Medium"),
    ("high", "High"),
]

CSS = b"""
.typhoon-temp-display {
    font-size: 64pt;
    font-weight: 300;
    font-variant-numeric: tabular-nums;
}
.typhoon-qr-frame {
    background-color: #ffffff;
    border-radius: 12px;
    padding: 14px;
}
.typhoon-setup-code {
    font-family: monospace;
    font-size: 20pt;
    font-weight: 600;
}
.typhoon-footer {
    border-top: 1px solid alpha(currentColor, 0.12);
    padding: 8px 16px;
}
"""


def _run_async(work, on_done):
    """Run blocking backend work in a daemon thread and dispatch result on GLib main loop."""
    def runner():
        try:
            result = work()
            GLib.idle_add(on_done, result, None)
        except Exception as exc:
            GLib.idle_add(on_done, None, exc)

    threading.Thread(target=runner, daemon=True).start()


def _qr_texture(uri: str, scale: int = 8) -> Gdk.Texture | None:
    matrix = generate_qr_matrix(uri)
    if not matrix:
        return None
    rows = len(matrix)
    cols = len(matrix[0])
    width = cols * scale
    height = rows * scale
    buf = bytearray(width * height * 3)
    for r, row in enumerate(matrix):
        for c, dark in enumerate(row):
            val = 0 if dark else 255
            for dy in range(scale):
                y = r * scale + dy
                base = (y * width + c * scale) * 3
                for dx in range(scale):
                    idx = base + dx * 3
                    buf[idx] = val
                    buf[idx + 1] = val
                    buf[idx + 2] = val
    gbytes = GLib.Bytes.new(bytes(buf))
    return Gdk.MemoryTexture.new(width, height, Gdk.MemoryFormat.R8G8B8, gbytes, width * 3)


class SetupDialog(Adw.Dialog):
    """Connection Settings modal dialog for Local Wi-Fi and Tornado Cloud."""

    def __init__(self, parent_window: "TyphoonGtkWindow"):
        super().__init__()
        self.parent_window = parent_window
        self.set_title("Connect your Tornado")
        self.set_content_width(540)
        self.set_content_height(640)
        self.connect("closed", self._on_closed)

        self.toolbar_view = Adw.ToolbarView()
        self.set_child(self.toolbar_view)

        header = Adw.HeaderBar()
        self.view_stack = Adw.ViewStack()
        switcher = Adw.ViewSwitcher()
        switcher.set_stack(self.view_stack)
        switcher.set_policy(Adw.ViewSwitcherPolicy.WIDE)
        header.set_title_widget(switcher)
        self.toolbar_view.add_top_bar(header)

        # Build pages
        self._build_local_page()
        self._build_cloud_page()
        self.toolbar_view.set_content(self.view_stack)

        # Bottom error + status bar
        bottom_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        bottom_box.add_css_class("typhoon-footer")
        self.error_label = Gtk.Label(xalign=0, wrap=True, selectable=True)
        self.error_label.add_css_class("warning")
        self.error_label.set_visible(False)
        bottom_box.append(self.error_label)

        activity_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.spinner = Gtk.Spinner()
        self.activity_label = Gtk.Label(label="", xalign=0, ellipsize=Pango.EllipsizeMode.END)
        self.activity_label.add_css_class("dim-label")
        self.activity_label.add_css_class("caption")
        activity_row.append(self.spinner)
        activity_row.append(self.activity_label)
        bottom_box.append(activity_row)
        self.toolbar_view.add_bottom_bar(bottom_box)

        if parent_window.uses_cloud:
            self.view_stack.set_visible_child_name("cloud")
        else:
            self.view_stack.set_visible_child_name("local")
        self.sync_from_window()

    def _build_local_page(self):
        page = Adw.PreferencesPage()

        intro_group = Adw.PreferencesGroup()
        intro_row = Adw.ActionRow(
            title="Use your existing Wi-Fi pairing",
            subtitle=(
                "Keep the air conditioner on its 2.4 GHz Wi-Fi. This computer must share "
                "the same local network (5 GHz is fine when bridged). No password is needed "
                "for local control."
            ),
        )
        intro_row.add_prefix(Gtk.Image.new_from_icon_name("network-wireless-symbolic"))
        intro_group.add(intro_row)

        self.discover_button = Gtk.Button(label="Find Air Conditioner")
        self.discover_button.add_css_class("suggested-action")
        self.discover_button.add_css_class("pill")
        self.discover_button.set_halign(Gtk.Align.CENTER)
        self.discover_button.set_margin_top(12)
        self.discover_button.connect("clicked", lambda *_: self.parent_window.discover())
        intro_group.add(self.discover_button)
        page.add(intro_group)

        self.discovered_group = Adw.PreferencesGroup(title="Discovered Air Conditioners")
        self.discovered_group.set_visible(False)
        self.discovered_rows: list[Gtk.Widget] = []
        page.add(self.discovered_group)

        self.empty_local_group = Adw.PreferencesGroup(title="Nothing Found Yet")
        self.empty_local_group.set_visible(False)
        empty_row = Adw.ActionRow(
            title="Check your network and firewall",
            subtitle=(
                "Check whether Tornado WiFi 3 sees the unit online. Ensure your firewall allows "
                "local UDP discovery, and check that your router does not isolate Wi-Fi clients."
            ),
        )
        self.empty_local_group.add(empty_row)
        guide_row = Adw.ActionRow(
            title="Need to reconnect an offline unit?",
            subtitle="Reconnect it in Tornado WiFi 3 on your phone using your remote's pairing guide.",
        )
        guide_btn = Gtk.LinkButton.new_with_label(
            "https://www.youtube.com/watch?v=UggjlfWnQ0k&t=90s", "Pairing Guide"
        )
        guide_btn.set_valign(Gtk.Align.CENTER)
        guide_row.add_suffix(guide_btn)
        self.empty_local_group.add(guide_row)
        page.add(self.empty_local_group)

        manual_group = Adw.PreferencesGroup()
        self.manual_expander = Adw.ExpanderRow(
            title="Enter device details manually",
            subtitle="Find the IP and MAC address in your router's connected devices.",
        )
        self.host_entry = Adw.EntryRow(title="IP Address")
        self.find_ip_button = Gtk.Button(label="Find at IP")
        self.find_ip_button.set_valign(Gtk.Align.CENTER)
        self.find_ip_button.connect("clicked", lambda *_: self.parent_window.discover(self.host_entry.get_text().strip()))
        self.host_entry.add_suffix(self.find_ip_button)
        self.host_entry.connect("changed", lambda *_: self._update_manual_buttons())
        self.manual_expander.add_row(self.host_entry)

        self.mac_entry = Adw.EntryRow(title="MAC Address (aa:bb:cc:dd:ee:ff)")
        self.mac_entry.connect("changed", lambda *_: self._update_manual_buttons())
        self.manual_expander.add_row(self.mac_entry)

        self.name_entry = Adw.EntryRow(title="Device Name")
        self.name_entry.set_text("Tornado SMART-22X")
        self.manual_expander.add_row(self.name_entry)

        save_row = Adw.ActionRow()
        self.manual_connect_button = Gtk.Button(label="Save and Connect")
        self.manual_connect_button.add_css_class("suggested-action")
        self.manual_connect_button.set_valign(Gtk.Align.CENTER)
        self.manual_connect_button.connect("clicked", self._on_manual_connect)
        save_row.add_suffix(self.manual_connect_button)
        self.manual_expander.add_row(save_row)

        manual_group.add(self.manual_expander)
        page.add(manual_group)

        self.view_stack.add_titled_with_icon(page, "local", "Local Wi-Fi", "network-wireless-symbolic")

    def _build_cloud_page(self):
        page = Adw.PreferencesPage()

        intro_group = Adw.PreferencesGroup()
        intro_row = Adw.ActionRow(
            title="Tornado WiFi 3 Account",
            subtitle=(
                "Use Tornado's internet service when local discovery cannot reach the unit. "
                "Choose USA for accounts registered in Israel. Sessions are saved in Linux "
                "Secret Service (GNOME Keyring / KWallet); your password is never stored."
            ),
        )
        intro_row.add_prefix(Gtk.Image.new_from_icon_name("weather-overcast-symbolic"))
        intro_group.add(intro_row)
        page.add(intro_group)

        creds_group = Adw.PreferencesGroup(title="Account Sign-In")
        self.email_entry = Adw.EntryRow(title="Tornado Account Email")
        self.email_entry.connect("changed", lambda *_: self._update_cloud_buttons())
        creds_group.add(self.email_entry)

        self.password_entry = Adw.PasswordEntryRow(title="Tornado Account Password")
        self.password_entry.connect("changed", lambda *_: self._update_cloud_buttons())
        creds_group.add(self.password_entry)

        self.region_row = Adw.ComboRow(title="Account Region")
        self.region_row.set_model(Gtk.StringList.new(["USA (Israel)", "Europe"]))
        creds_group.add(self.region_row)

        actions_row = Adw.ActionRow()
        btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        btn_box.set_valign(Gtk.Align.CENTER)
        self.cloud_signin_button = Gtk.Button(label="Sign In")
        self.cloud_signin_button.add_css_class("suggested-action")
        self.cloud_signin_button.connect("clicked", self._on_cloud_signin)
        self.cloud_saved_button = Gtk.Button(label="Use Saved Session")
        self.cloud_saved_button.connect("clicked", lambda *_: self.parent_window.list_cloud_devices())
        btn_box.append(self.cloud_signin_button)
        btn_box.append(self.cloud_saved_button)
        actions_row.add_suffix(btn_box)
        creds_group.add(actions_row)
        page.add(creds_group)

        self.cloud_devices_group = Adw.PreferencesGroup(title="Account Air Conditioners")
        self.cloud_devices_group.set_visible(False)
        self.cloud_device_rows: list[Gtk.Widget] = []
        page.add(self.cloud_devices_group)

        self.cloud_signout_group = Adw.PreferencesGroup()
        self.cloud_signout_group.set_visible(False)
        signout_row = Adw.ActionRow(title="Saved Cloud Session")
        self.cloud_signout_button = Gtk.Button(label="Sign Out and Remove Session")
        self.cloud_signout_button.add_css_class("destructive-action")
        self.cloud_signout_button.set_valign(Gtk.Align.CENTER)
        self.cloud_signout_button.connect("clicked", self._on_cloud_signout)
        signout_row.add_suffix(self.cloud_signout_button)
        self.cloud_signout_group.add(signout_row)
        page.add(self.cloud_signout_group)

        self.view_stack.add_titled_with_icon(page, "cloud", "Tornado Account", "weather-overcast-symbolic")

    def _on_closed(self, *_):
        self.password_entry.set_text("")
        self.parent_window.setup_dialog = None

    def _on_manual_connect(self, *_):
        host = self.host_entry.get_text().strip()
        mac = self.mac_entry.get_text().strip()
        name = self.name_entry.get_text().strip() or "Tornado air conditioner"
        if host and mac:
            self.parent_window.connect_device(ACDevice(host=host, mac=mac, name=name))

    def _on_cloud_signin(self, *_):
        email = self.email_entry.get_text().strip()
        password = self.password_entry.get_text()
        self.password_entry.set_text("")
        region = "usa" if self.region_row.get_selected() == 0 else "eu"
        if email and password:
            self.parent_window.cloud_login(email, password, region)

    def _on_cloud_signout(self, *_):
        self.password_entry.set_text("")
        self.parent_window.cloud_logout()

    def _update_manual_buttons(self):
        busy = self.parent_window.busy
        host = self.host_entry.get_text().strip()
        mac = self.mac_entry.get_text().strip()
        self.find_ip_button.set_sensitive(not busy and bool(host))
        self.manual_connect_button.set_sensitive(not busy and bool(host) and bool(mac))

    def _update_cloud_buttons(self):
        busy = self.parent_window.busy
        email = self.email_entry.get_text().strip()
        password = self.password_entry.get_text()
        self.cloud_signin_button.set_sensitive(not busy and bool(email) and bool(password))
        self.cloud_saved_button.set_sensitive(not busy)
        self.cloud_saved_button.set_label(
            "Refresh Account Devices" if self.parent_window.cloud_session_available else "Use Saved Session"
        )
        self.cloud_signout_button.set_sensitive(not busy)
        self.cloud_signout_group.set_visible(self.parent_window.cloud_session_available)

    def _rebuild_device_group(self, group: Adw.PreferencesGroup, existing: list[Gtk.Widget], devices: list[ACDevice]):
        for row in existing:
            group.remove(row)
        existing.clear()
        for dev in devices:
            row = Adw.ActionRow(title=dev.title, subtitle=dev.host)
            row.add_prefix(Gtk.Image.new_from_icon_name("weather-windy-symbolic"))
            btn = Gtk.Button(label="Connect")
            btn.set_valign(Gtk.Align.CENTER)
            btn.set_sensitive(not self.parent_window.busy)
            btn.connect("clicked", lambda _b, d=dev: self.parent_window.connect_device(d))
            row.add_suffix(btn)
            group.add(row)
            existing.append(row)
        group.set_visible(bool(devices))

    def sync_from_window(self):
        win = self.parent_window
        busy = win.busy
        self.set_can_close(not busy)
        self.discover_button.set_sensitive(not busy)
        self.email_entry.set_sensitive(not busy)
        self.password_entry.set_sensitive(not busy)
        self.region_row.set_sensitive(not busy)
        self._update_manual_buttons()
        self._update_cloud_buttons()

        self._rebuild_device_group(self.discovered_group, self.discovered_rows, win.discovered)
        self.empty_local_group.set_visible(win.has_searched and not win.discovered and not busy and win.error is None)
        self._rebuild_device_group(self.cloud_devices_group, self.cloud_device_rows, win.cloud_devices)

        if win.error:
            self.error_label.set_text(win.error)
            self.error_label.set_visible(True)
        else:
            self.error_label.set_visible(False)

        self.spinner.set_visible(busy)
        if busy:
            self.spinner.start()
        else:
            self.spinner.stop()
        self.activity_label.set_text(win.activity)


class HomeKitPage(Gtk.Box):
    """Apple Home bridge status and pairing view."""

    def __init__(self, parent_window: "TyphoonGtkWindow"):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.parent_window = parent_window
        self.status: HomeKitBridgeState | None = None
        self.busy = False
        self.error: str | None = None
        self.pairing_code: str | None = None
        self.pairing_uri: str | None = None

        toolbar = Adw.ToolbarView()
        self.append(toolbar)

        header = Adw.HeaderBar()
        header.set_title_widget(Adw.WindowTitle(title="Apple Home", subtitle=""))
        self.refresh_btn = Gtk.Button.new_from_icon_name("view-refresh-symbolic")
        self.refresh_btn.set_tooltip_text("Refresh bridge status")
        self.refresh_btn.connect("clicked", lambda *_: self.refresh())
        header.pack_end(self.refresh_btn)
        toolbar.add_top_bar(header)

        page = Adw.PreferencesPage()
        toolbar.set_content(page)

        intro_group = Adw.PreferencesGroup()
        intro_row = Adw.ActionRow(
            title="Your Air Conditioner in Apple Home",
            subtitle=(
                "This computer can bridge your configured air conditioner to Apple Home. "
                "Keep this computer awake, signed in, and on the same network as the air conditioner. "
                "The bridge runs as a systemd user service when enabled."
            ),
        )
        intro_row.add_prefix(Gtk.Image.new_from_icon_name("go-home-symbolic"))
        intro_group.add(intro_row)
        page.add(intro_group)

        self.status_group = Adw.PreferencesGroup(title="Bridge Status")
        self.row_service = Adw.ActionRow(title="Background service")
        self.row_enabled = Adw.ActionRow(title="Start at sign-in")
        self.row_ac = Adw.ActionRow(title="Air conditioner")
        self.row_paired = Adw.ActionRow(title="Apple Home")
        self.row_device = Adw.ActionRow(title="Device")
        self.row_last_seen = Adw.ActionRow(title="Last device read")
        self.row_address = Adw.ActionRow(title="Bridge address")

        for row in (
            self.row_service,
            self.row_enabled,
            self.row_ac,
            self.row_paired,
            self.row_device,
            self.row_last_seen,
            self.row_address,
        ):
            self.status_group.add(row)

        btn_row = Adw.ActionRow()
        btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        btn_box.set_valign(Gtk.Align.CENTER)
        self.enable_btn = Gtk.Button(label="Enable Bridge")
        self.enable_btn.add_css_class("suggested-action")
        self.enable_btn.connect("clicked", lambda *_: self._request("enable"))
        self.disable_btn = Gtk.Button(label="Disable Bridge")
        self.disable_btn.add_css_class("destructive-action")
        self.disable_btn.connect("clicked", lambda *_: self.disable())
        btn_box.append(self.enable_btn)
        btn_box.append(self.disable_btn)
        btn_row.add_suffix(btn_box)
        self.status_group.add(btn_row)
        self.status_group.set_visible(False)
        page.add(self.status_group)

        self.pairing_group = Adw.PreferencesGroup(
            title="Pair With Apple Home",
            description=(
                "On your iPhone or iPad, open Apple's Home app and choose Add Accessory. "
                "Scan the bridge's QR code here or enter its setup code."
            ),
        )
        self.show_pairing_row = Adw.ActionRow(title="Pairing Code")
        self.show_pairing_btn = Gtk.Button(label="Show Pairing Code")
        self.show_pairing_btn.set_valign(Gtk.Align.CENTER)
        self.show_pairing_btn.connect("clicked", lambda *_: self._request("pairing"))
        self.show_pairing_row.add_suffix(self.show_pairing_btn)
        self.pairing_group.add(self.show_pairing_row)

        self.pairing_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.pairing_box.set_halign(Gtk.Align.CENTER)
        self.pairing_box.set_margin_top(12)
        self.pairing_box.set_margin_bottom(12)
        self.qr_frame = Gtk.Box()
        self.qr_frame.add_css_class("typhoon-qr-frame")
        self.qr_picture = Gtk.Picture()
        self.qr_picture.set_size_request(200, 200)
        self.qr_picture.set_can_shrink(True)
        self.qr_frame.append(self.qr_picture)
        self.pairing_box.append(self.qr_frame)

        self.setup_code_label = Gtk.Label(selectable=True)
        self.setup_code_label.add_css_class("typhoon-setup-code")
        self.pairing_box.append(self.setup_code_label)

        hide_btn = Gtk.Button(label="Hide Pairing Code")
        hide_btn.connect("clicked", lambda *_: self.hide_pairing())
        self.pairing_box.append(hide_btn)
        self.pairing_box.set_visible(False)
        self.pairing_group.add(self.pairing_box)

        self.paired_note_row = Adw.ActionRow(
            title="Existing Pairing",
            subtitle="This bridge already has a Home pairing. Its pairing state is preserved when you disable or restart it.",
        )
        self.paired_note_row.set_visible(False)
        self.pairing_group.add(self.paired_note_row)
        self.pairing_group.set_visible(False)
        page.add(self.pairing_group)

        self.error_group = Adw.PreferencesGroup(title="Bridge Needs Attention")
        self.error_label = Gtk.Label(xalign=0, wrap=True, selectable=True)
        self.error_label.add_css_class("warning")
        self.error_label.set_margin_top(8)
        self.error_label.set_margin_bottom(8)
        self.error_group.add(self.error_label)
        self.error_group.set_visible(False)
        page.add(self.error_group)

        self.busy_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.busy_row.set_halign(Gtk.Align.CENTER)
        self.busy_row.set_margin_top(12)
        self.busy_spinner = Gtk.Spinner()
        self.busy_row.append(self.busy_spinner)
        self.busy_row.append(Gtk.Label(label="Reading bridge status…"))
        self.busy_row.set_visible(False)
        busy_group = Adw.PreferencesGroup()
        busy_group.add(self.busy_row)
        page.add(busy_group)

        self._render()

    def refresh(self):
        self._request("status")

    def disable(self):
        self.hide_pairing()
        self._request("disable")

    def hide_pairing(self):
        self.pairing_code = None
        self.pairing_uri = None
        self._render()

    def _request(self, action: str):
        if self.busy:
            return
        self.busy = True
        self.error = None
        self._render()

        def work():
            resp = run_backend(["homekit", action])
            raw = resp.get("homekit")
            if not isinstance(raw, dict):
                raise BackendError("The bridge did not report its status.")
            return HomeKitBridgeState.from_dict(raw)

        def done(result: HomeKitBridgeState | None, exc: Exception | None):
            self.busy = False
            if exc is not None:
                self.error = str(exc)
            elif result is not None:
                self.status = result
                if action == "pairing":
                    if not result.pincode or not result.setup_uri:
                        self.error = "The bridge has not made a pairing code available. Enable it, then refresh."
                    else:
                        self.pairing_code = result.pincode
                        self.pairing_uri = result.setup_uri
            self._render()

        _run_async(work, done)

    def _render(self):
        self.refresh_btn.set_sensitive(not self.busy)
        self.busy_row.set_visible(self.busy)
        if self.busy:
            self.busy_spinner.start()
        else:
            self.busy_spinner.stop()

        if self.error:
            self.error_label.set_text(self.error)
            self.error_group.set_visible(True)
        else:
            self.error_group.set_visible(False)

        st = self.status
        if st is None:
            self.status_group.set_visible(False)
            self.pairing_group.set_visible(False)
            return

        self.status_group.set_visible(True)
        self.status_group.set_title("Bridge Status" if self.error is None else "Last Reported Bridge Status")
        self.row_service.set_subtitle("Running" if st.running else "Stopped")
        self.row_enabled.set_subtitle("Enabled" if st.enabled else "Disabled")
        self.row_ac.set_subtitle("Responding" if st.available else "No recent verified read")
        self.row_paired.set_subtitle("Paired" if st.paired else "Not paired")

        self.row_device.set_visible(bool(st.device_name))
        if st.device_name:
            self.row_device.set_subtitle(st.device_name)

        self.row_last_seen.set_visible(st.last_seen is not None)
        if st.last_seen is not None:
            ts = datetime.fromtimestamp(st.last_seen).strftime("%b %d, %H:%M:%S")
            self.row_last_seen.set_subtitle(ts)

        self.row_address.set_visible(bool(st.address))
        if st.address:
            self.row_address.set_subtitle(f"{st.address}:{st.port}")

        self.enable_btn.set_visible(not st.running or not st.enabled)
        self.enable_btn.set_sensitive(not self.busy)
        self.disable_btn.set_visible(st.enabled or st.running)
        self.disable_btn.set_sensitive(not self.busy)

        self.pairing_group.set_visible(True)
        self.paired_note_row.set_visible(st.paired)
        if self.pairing_code and self.pairing_uri:
            self.show_pairing_row.set_visible(False)
            self.pairing_box.set_visible(True)
            self.setup_code_label.set_text(self.pairing_code)
            tex = _qr_texture(self.pairing_uri)
            self.qr_frame.set_visible(tex is not None)
            if tex is not None:
                self.qr_picture.set_paintable(tex)
        else:
            self.show_pairing_row.set_visible(True)
            self.show_pairing_btn.set_sensitive(not self.busy and st.configured)
            self.pairing_box.set_visible(False)


class TyphoonGtkWindow(Adw.ApplicationWindow):
    """Main GNOME/GTK4/Libadwaita window for Typhoon."""

    def __init__(self, app: Adw.Application):
        super().__init__(application=app, title="Typhoon")
        self.set_default_size(880, 740)
        self.set_size_request(720, 600)

        self.device: ACDevice | None = None
        self.state: ACState | None = None
        self.discovered: list[ACDevice] = []
        self.cloud_devices: list[ACDevice] = []
        self.has_searched = False
        self.cloud_session_available = False
        self.busy = False
        self.connected = False
        self.error: str | None = None
        self.confirmation: str | None = None
        self.activity = "Starting controller…"
        self.last_read: datetime | None = None
        self.setup_dialog: SetupDialog | None = None
        self._suppress_signals = False
        self._active_page = "climate"

        self._build_ui()
        self._start_controller()

        GLib.timeout_add_seconds(30, self._periodic_climate_refresh)
        GLib.timeout_add_seconds(5, self._periodic_homekit_refresh)

    @property
    def can_control(self) -> bool:
        return self.connected and not self.busy and self.state is not None and self.device is not None and self.device.control_identity is not None

    @property
    def uses_cloud(self) -> bool:
        return self.device is not None and self.device.is_cloud

    def _build_ui(self):
        self.split_view = Adw.NavigationSplitView()
        self.split_view.set_min_sidebar_width(220)
        self.split_view.set_max_sidebar_width(300)
        self.set_content(self.split_view)

        # Sidebar
        sidebar_toolbar = Adw.ToolbarView()
        sidebar_header = Adw.HeaderBar()
        sidebar_header.set_title_widget(Adw.WindowTitle(title="Typhoon", subtitle=""))
        sidebar_toolbar.add_top_bar(sidebar_header)

        self.sidebar_list = Gtk.ListBox()
        self.sidebar_list.add_css_class("navigation-sidebar")
        self.sidebar_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.sidebar_list.connect("row-selected", self._on_sidebar_selected)

        self.row_nav_climate = self._make_sidebar_row("Air Conditioner", "weather-windy-symbolic", "climate")
        self.row_nav_home = self._make_sidebar_row("Apple Home", "go-home-symbolic", "home")
        self.sidebar_list.append(self.row_nav_climate)
        self.sidebar_list.append(self.row_nav_home)
        sidebar_toolbar.set_content(self.sidebar_list)

        self.sidebar_settings_btn = Gtk.Button()
        settings_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        settings_box.append(Gtk.Image.new_from_icon_name("emblem-system-symbolic"))
        settings_box.append(Gtk.Label(label="Connection Settings…"))
        self.sidebar_settings_btn.set_child(settings_box)
        self.sidebar_settings_btn.add_css_class("flat")
        self.sidebar_settings_btn.set_margin_start(12)
        self.sidebar_settings_btn.set_margin_end(12)
        self.sidebar_settings_btn.set_margin_top(8)
        self.sidebar_settings_btn.set_margin_bottom(12)
        self.sidebar_settings_btn.connect("clicked", lambda *_: self.open_setup())
        sidebar_toolbar.add_bottom_bar(self.sidebar_settings_btn)

        sidebar_page = Adw.NavigationPage.new(sidebar_toolbar, "Typhoon")
        self.split_view.set_sidebar(sidebar_page)

        # Detail stack
        self.detail_stack = Gtk.Stack()
        self.detail_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)

        self._build_climate_page()
        self.homekit_page = HomeKitPage(self)
        self.detail_stack.add_named(self.climate_container, "climate")
        self.detail_stack.add_named(self.homekit_page, "home")

        content_page = Adw.NavigationPage.new(self.detail_stack, "Air Conditioner")
        self.split_view.set_content(content_page)

        self.sidebar_list.select_row(self.row_nav_climate)

    def _make_sidebar_row(self, title: str, icon_name: str, tag: str) -> Gtk.ListBoxRow:
        row = Gtk.ListBoxRow()
        row._typhoon_tag = tag  # type: ignore[attr-defined]
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        box.set_margin_start(8)
        box.set_margin_end(8)
        box.set_margin_top(8)
        box.set_margin_bottom(8)
        box.append(Gtk.Image.new_from_icon_name(icon_name))
        box.append(Gtk.Label(label=title, xalign=0))
        row.set_child(box)
        return row

    def _build_climate_page(self):
        self.climate_container = Adw.ToolbarView()

        header = Adw.HeaderBar()
        self.climate_title = Adw.WindowTitle(title="Air Conditioner", subtitle="")
        header.set_title_widget(self.climate_title)

        self.refresh_btn = Gtk.Button.new_from_icon_name("view-refresh-symbolic")
        self.refresh_btn.set_tooltip_text("Refresh live state (Ctrl+R)")
        self.refresh_btn.connect("clicked", lambda *_: self.refresh())
        header.pack_end(self.refresh_btn)

        self.settings_btn = Gtk.Button.new_from_icon_name("emblem-system-symbolic")
        self.settings_btn.set_tooltip_text("Connection settings (Ctrl+,)")
        self.settings_btn.connect("clicked", lambda *_: self.open_setup())
        header.pack_end(self.settings_btn)
        self.climate_container.add_top_bar(header)

        # Scrollable main area
        self.climate_page = Adw.PreferencesPage()
        self.climate_container.set_content(self.climate_page)

        # Empty state
        self.empty_group = Adw.PreferencesGroup()
        self.empty_status = Adw.StatusPage(
            icon_name="weather-windy-symbolic",
            title="Connect Your Air Conditioner",
            description="Use your existing Wi-Fi pairing or Tornado account to control temperature, power, and airflow.",
        )
        self.empty_connect_btn = Gtk.Button(label="Connect")
        self.empty_connect_btn.add_css_class("suggested-action")
        self.empty_connect_btn.add_css_class("pill")
        self.empty_connect_btn.set_halign(Gtk.Align.CENTER)
        self.empty_connect_btn.connect("clicked", lambda *_: self.open_setup())
        self.empty_status.set_child(self.empty_connect_btn)
        self.empty_group.add(self.empty_status)
        self.climate_page.add(self.empty_group)

        # Thermostat group
        self.thermostat_group = Adw.PreferencesGroup()
        thermo_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        thermo_card.set_halign(Gtk.Align.CENTER)
        thermo_card.set_margin_top(16)
        thermo_card.set_margin_bottom(16)

        badge_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        badge_box.set_halign(Gtk.Align.CENTER)
        self.conn_badge_icon = Gtk.Image.new_from_icon_name("network-wireless-symbolic")
        self.conn_badge_label = Gtk.Label(label="Last reported settings")
        self.conn_badge_label.add_css_class("dim-label")
        badge_box.append(self.conn_badge_icon)
        badge_box.append(self.conn_badge_label)
        thermo_card.append(badge_box)

        self.temp_label = Gtk.Label(label="24°")
        self.temp_label.add_css_class("typhoon-temp-display")
        thermo_card.append(self.temp_label)

        self.mode_status_label = Gtk.Label(label="Powered off")
        self.mode_status_label.add_css_class("title-3")
        self.mode_status_label.add_css_class("dim-label")
        thermo_card.append(self.mode_status_label)

        stepper_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        stepper_box.set_halign(Gtk.Align.CENTER)
        self.temp_down_btn = Gtk.Button.new_from_icon_name("list-remove-symbolic")
        self.temp_down_btn.add_css_class("circular")
        self.temp_down_btn.set_tooltip_text("Decrease temperature by 0.5 °C")
        self.temp_down_btn.connect("clicked", lambda *_: self._step_temperature(-0.5))

        stepper_lbl = Gtk.Label(label="Set temperature")
        stepper_lbl.add_css_class("dim-label")

        self.temp_up_btn = Gtk.Button.new_from_icon_name("list-add-symbolic")
        self.temp_up_btn.add_css_class("circular")
        self.temp_up_btn.set_tooltip_text("Increase temperature by 0.5 °C")
        self.temp_up_btn.connect("clicked", lambda *_: self._step_temperature(0.5))

        stepper_box.append(self.temp_down_btn)
        stepper_box.append(stepper_lbl)
        stepper_box.append(self.temp_up_btn)
        thermo_card.append(stepper_box)

        self.power_btn = Gtk.Button(label="Turn On")
        self.power_btn.add_css_class("suggested-action")
        self.power_btn.add_css_class("pill")
        self.power_btn.set_halign(Gtk.Align.CENTER)
        self.power_btn.set_margin_top(6)
        self.power_btn.connect("clicked", self._on_power_clicked)
        thermo_card.append(self.power_btn)

        self.thermostat_group.add(thermo_card)
        self.thermostat_group.set_visible(False)
        self.climate_page.add(self.thermostat_group)

        # Climate controls group
        self.controls_group = Adw.PreferencesGroup(title="Climate")

        mode_row = Adw.ActionRow(title="Mode")
        mode_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        mode_box.add_css_class("linked")
        mode_box.set_valign(Gtk.Align.CENTER)
        self.mode_buttons: dict[str, Gtk.ToggleButton] = {}
        first_mode_btn: Gtk.ToggleButton | None = None
        for key, label in MODES:
            btn = Gtk.ToggleButton(label=label)
            if first_mode_btn is None:
                first_mode_btn = btn
            else:
                btn.set_group(first_mode_btn)
            btn.connect("toggled", self._on_mode_toggled, key)
            mode_box.append(btn)
            self.mode_buttons[key] = btn
        mode_row.add_suffix(mode_box)
        self.controls_group.add(mode_row)

        fan_row = Adw.ActionRow(title="Fan speed")
        self.fan_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        self.fan_box.add_css_class("linked")
        self.fan_box.set_valign(Gtk.Align.CENTER)
        self.fan_buttons: dict[str, Gtk.ToggleButton] = {}
        first_fan_btn: Gtk.ToggleButton | None = None
        for key, label in FANS:
            btn = Gtk.ToggleButton(label=label)
            if first_fan_btn is None:
                first_fan_btn = btn
            else:
                btn.set_group(first_fan_btn)
            btn.connect("toggled", self._on_fan_toggled, key)
            self.fan_box.append(btn)
            self.fan_buttons[key] = btn
        self.extra_fan_btn = Gtk.ToggleButton(label="")
        if first_fan_btn is not None:
            self.extra_fan_btn.set_group(first_fan_btn)
        self.extra_fan_btn.set_sensitive(False)
        self.extra_fan_btn.set_visible(False)
        self.fan_box.append(self.extra_fan_btn)
        fan_row.add_suffix(self.fan_box)
        self.controls_group.add(fan_row)

        self.swing_switch_row = Adw.SwitchRow(title="Swing")
        self.swing_switch_row.connect("notify::active", self._on_swing_changed)
        self.controls_group.add(self.swing_switch_row)
        self.swing_na_row = Adw.ActionRow(title="Swing", subtitle="Not reported")
        self.swing_na_row.set_visible(False)
        self.controls_group.add(self.swing_na_row)

        self.display_switch_row = Adw.SwitchRow(title="Unit display")
        self.display_switch_row.connect("notify::active", self._on_display_changed)
        self.controls_group.add(self.display_switch_row)
        self.display_na_row = Adw.ActionRow(title="Unit display", subtitle="Not reported")
        self.display_na_row.set_visible(False)
        self.controls_group.add(self.display_na_row)

        self.ambient_row = Adw.ActionRow(title="Room temperature", subtitle="Not reported")
        self.controls_group.add(self.ambient_row)

        self.controls_group.set_visible(False)
        self.climate_page.add(self.controls_group)

        # Error group
        self.error_group = Adw.PreferencesGroup(title="Connection Needs Attention")
        self.error_label = Gtk.Label(xalign=0, wrap=True, selectable=True)
        self.error_label.add_css_class("warning")
        self.error_label.set_margin_top(6)
        self.error_label.set_margin_bottom(6)
        self.error_group.add(self.error_label)
        retry_row = Adw.ActionRow()
        self.error_refresh_btn = Gtk.Button(label="Refresh")
        self.error_refresh_btn.set_valign(Gtk.Align.CENTER)
        self.error_refresh_btn.connect("clicked", lambda *_: self.refresh())
        retry_row.add_suffix(self.error_refresh_btn)
        self.error_group.add(retry_row)
        self.error_group.set_visible(False)
        self.climate_page.add(self.error_group)

        # Confirmation group
        self.confirm_group = Adw.PreferencesGroup()
        self.confirm_row = Adw.ActionRow(title="")
        self.confirm_row.add_prefix(Gtk.Image.new_from_icon_name("emblem-ok-symbolic"))
        self.confirm_group.add(self.confirm_row)
        self.confirm_group.set_visible(False)
        self.climate_page.add(self.confirm_group)

        # Persistent bottom footer
        footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        footer.add_css_class("typhoon-footer")
        self.footer_spinner = Gtk.Spinner()
        self.footer_icon = Gtk.Image.new_from_icon_name("emblem-ok-symbolic")
        self.footer_activity = Gtk.Label(label=self.activity, xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END)
        self.footer_activity.add_css_class("dim-label")
        self.footer_activity.add_css_class("caption")
        self.footer_time = Gtk.Label(label="", xalign=1)
        self.footer_time.add_css_class("dim-label")
        self.footer_time.add_css_class("caption")
        footer.append(self.footer_spinner)
        footer.append(self.footer_icon)
        footer.append(self.footer_activity)
        footer.append(self.footer_time)
        self.climate_container.add_bottom_bar(footer)

    def _on_sidebar_selected(self, _listbox, row):
        if row is None:
            return
        tag = getattr(row, "_typhoon_tag", "climate")
        if self._active_page == "home" and tag != "home":
            self.homekit_page.hide_pairing()
        self._active_page = tag
        self.detail_stack.set_visible_child_name(tag)
        if tag == "home":
            self.homekit_page.refresh()

    def open_setup(self):
        if self.busy:
            return
        if self.setup_dialog is None:
            self.setup_dialog = SetupDialog(self)
            self.setup_dialog.present(self)

    def _periodic_climate_refresh(self):
        if self.setup_dialog is None and self.device is not None and not self.busy:
            self.refresh()
        return True

    def _periodic_homekit_refresh(self):
        if self._active_page == "home" and self.homekit_page.pairing_code is None and not self.homekit_page.busy:
            self.homekit_page.refresh()
        return True

    def _start_controller(self):
        self.busy = True
        self.activity = "Starting controller…"
        self._render()

        def work():
            cfg = run_backend(["config"])
            raw_dev = cfg.get("device")
            if not raw_dev:
                return (None, None)
            dev = ACDevice.from_dict(raw_dev)
            status_resp = run_backend(["status"])
            return (dev, status_resp)

        def done(result, exc):
            self.busy = False
            if exc is not None:
                self._fail(exc)
            else:
                dev, status_resp = result
                self.device = dev
                self.cloud_session_available = dev is not None and dev.is_cloud
                if dev is None:
                    self.activity = "Ready to connect"
                    self._render()
                    self.open_setup()
                    return
                self._apply_status_response(status_resp)
            self._render()

        _run_async(work, done)

    def refresh(self):
        if self.busy or self.device is None:
            return
        self.busy = True
        self.error = None
        self.activity = "Reading air conditioner…"
        self._render()

        def done(resp, exc):
            self.busy = False
            if exc is not None:
                self._fail(exc)
            else:
                self._apply_status_response(resp)
            self._render()

        _run_async(lambda: run_backend(["status"]), done)

    def discover(self, host: str = ""):
        if self.busy:
            return
        self.busy = True
        self.error = None
        self.discovered = []
        self.has_searched = False
        self.activity = "Looking on your local network…"
        self._render()

        args = ["discover", "--timeout", "5"]
        if host:
            args += ["--host", host]

        def done(resp, exc):
            self.busy = False
            self.has_searched = True
            if exc is not None:
                self.error = str(exc)
                self.activity = "Discovery could not finish"
            else:
                self.discovered = [ACDevice.from_dict(d) for d in (resp.get("devices") or [])]
                self.activity = "No air conditioners found" if not self.discovered else "Choose your air conditioner"
            self._render()

        _run_async(lambda: run_backend(args), done)

    def connect_device(self, selected: ACDevice):
        if self.busy:
            return
        self.busy = True
        self.error = None
        self.confirmation = None
        self.connected = False
        self.activity = f"Connecting to {selected.title}…"
        self._render()

        def work():
            if selected.is_cloud:
                if not selected.cloud_id:
                    raise BackendError("This cloud device has no identity. Refresh the account's device list.")
                args = ["cloud-select", "--id", selected.cloud_id]
            else:
                args = ["configure", "--host", selected.host, "--mac", selected.mac, "--name", selected.title]
                if selected.devtype:
                    args += ["--devtype", selected.devtype]
                if selected.port is not None:
                    args += ["--port", str(selected.port)]
            run_backend(args)
            return run_backend(["status"])

        def done(resp, exc):
            self.busy = False
            if exc is not None:
                self._fail(exc)
            else:
                self.device = selected
                self.state = None
                self.last_read = None
                self._apply_status_response(resp)
                if self.connected and self.setup_dialog is not None:
                    self.setup_dialog.close()
            self._render()

        _run_async(work, done)

    def cloud_login(self, email: str, password: str, region: str):
        if self.busy:
            return
        self.busy = True
        self.error = None
        self.cloud_devices = []
        self.connected = False
        self.device = None
        self.state = None
        self.last_read = None
        self.confirmation = None
        self.activity = "Signing in to Tornado…"
        self._render()

        payload = json.dumps({"email": email, "password": password, "region": region}).encode("utf-8")

        def done(resp, exc):
            self.busy = False
            if exc is not None:
                self.error = str(exc)
                self.activity = "Sign-in could not finish"
            else:
                self.cloud_devices = [ACDevice.from_dict(d) for d in (resp.get("devices") or [])]
                self.cloud_session_available = True
                self.activity = (
                    "No air conditioners in this account"
                    if not self.cloud_devices
                    else "Choose your air conditioner"
                )
            self._render()

        _run_async(lambda: run_backend(["cloud-login", "--stdin"], input_data=payload), done)

    def list_cloud_devices(self):
        if self.busy:
            return
        self.busy = True
        self.error = None
        self.cloud_devices = []
        self.activity = "Reading your Tornado devices…"
        self._render()

        def done(resp, exc):
            self.busy = False
            if exc is not None:
                self.error = str(exc)
                self.activity = "Could not read the saved session"
            else:
                self.cloud_devices = [ACDevice.from_dict(d) for d in (resp.get("devices") or [])]
                self.cloud_session_available = True
                self.activity = (
                    "No air conditioners in this account"
                    if not self.cloud_devices
                    else "Choose your air conditioner"
                )
            self._render()

        _run_async(lambda: run_backend(["cloud-devices"]), done)

    def cloud_logout(self):
        if self.busy:
            return
        self.busy = True
        self.error = None
        self._render()

        def done(_resp, exc):
            self.busy = False
            if exc is not None:
                self.error = str(exc)
            else:
                self.cloud_devices = []
                self.cloud_session_available = False
                if self.uses_cloud:
                    self.device = None
                    self.state = None
                    self.connected = False
                    self.last_read = None
                    self.confirmation = None
                self.activity = "Connected over Wi-Fi" if self.connected else "Tornado account signed out"
            self._render()

        _run_async(lambda: run_backend(["cloud-logout"]), done)

    def set_setting(self, key: str, value: str):
        if not self.can_control or self.device is None or self.device.control_identity is None:
            return
        expected = self.device.control_identity
        self.busy = True
        self.error = None
        self.confirmation = None
        self.activity = "Applying change…"
        self._render()

        def work():
            run_backend(["set", "--expected-device", expected, f"--{key}", value])
            return run_backend(["status"])

        def done(resp, exc):
            self.busy = False
            if exc is not None:
                self._fail(exc)
            else:
                self._apply_status_response(resp)
                if self.connected:
                    if self.device is None or self.device.control_identity != expected:
                        self._fail(
                            BackendError(
                                "The selected air conditioner changed during the request. "
                                "Refresh and check the selected device before making another change."
                            )
                        )
                    elif self.state is None or not state_matches(self.state, key, value):
                        self._fail(
                            BackendError(
                                "The latest readback reported a different setting. "
                                "The reported state is shown; refresh before trying again."
                            )
                        )
                    else:
                        self.confirmation = (
                            "Settings reported by Tornado cloud"
                            if self.uses_cloud
                            else "Settings reported by air conditioner"
                        )
            self._render()

        _run_async(work, done)

    def _apply_status_response(self, resp: dict):
        raw_state = resp.get("state")
        if not isinstance(raw_state, dict):
            self._fail(BackendError("The air conditioner did not report its settings."))
            return
        self.state = ACState.from_dict(raw_state)
        if isinstance(resp.get("device"), dict):
            self.device = ACDevice.from_dict(resp["device"])
        if resp.get("verified") is not True:
            self._fail(
                BackendError(
                    "Settings were returned without a verified fresh readback. "
                    "Refresh to establish a live connection."
                )
            )
            return
        self.last_read = datetime.now()
        self.connected = True
        self.activity = "Connected through Tornado cloud" if self.uses_cloud else "Connected over Wi-Fi"
        self.error = None

    def _fail(self, exc: Exception):
        self.error = str(exc)
        self.connected = False
        self.confirmation = None
        self.activity = "Connection needs attention"

    def _step_temperature(self, delta: float):
        if not self.can_control or self.state is None:
            return
        target = round((self.state.temperature + delta) * 2) / 2
        target = max(16.0, min(32.0, target))
        if abs(target - self.state.temperature) >= 0.1:
            self.set_setting("temperature", str(target))

    def _on_power_clicked(self, *_):
        if self.can_control and self.state is not None:
            self.set_setting("power", "off" if self.state.power else "on")

    def _on_mode_toggled(self, btn: Gtk.ToggleButton, key: str):
        if self._suppress_signals or not btn.get_active():
            return
        if self.can_control and self.state is not None and self.state.mode != key:
            self.set_setting("mode", key)

    def _on_fan_toggled(self, btn: Gtk.ToggleButton, key: str):
        if self._suppress_signals or not btn.get_active():
            return
        if self.can_control and self.state is not None and self.state.fan != key:
            self.set_setting("fan", key)

    def _on_swing_changed(self, row: Adw.SwitchRow, _param):
        if self._suppress_signals:
            return
        if self.can_control and self.state is not None and self.state.swing is not None:
            if row.get_active() != self.state.swing:
                self.set_setting("swing", "on" if row.get_active() else "off")

    def _on_display_changed(self, row: Adw.SwitchRow, _param):
        if self._suppress_signals:
            return
        if self.can_control and self.state is not None and self.state.display is not None:
            if row.get_active() != self.state.display:
                self.set_setting("display", "on" if row.get_active() else "off")

    def _render(self):
        self._suppress_signals = True
        try:
            self.climate_title.set_title(self.device.title if self.device else "Air Conditioner")
            self.refresh_btn.set_sensitive(not self.busy and self.device is not None)
            self.settings_btn.set_sensitive(not self.busy)
            self.sidebar_settings_btn.set_sensitive(not self.busy)
            self.empty_connect_btn.set_sensitive(not self.busy)

            if self.state is not None:
                st = self.state
                self.empty_group.set_visible(False)
                self.thermostat_group.set_visible(True)
                self.controls_group.set_visible(True)

                if self.connected:
                    self.conn_badge_label.set_text(
                        "Connected through Tornado cloud" if self.uses_cloud else "Connected over Wi-Fi"
                    )
                else:
                    self.conn_badge_label.set_text("Last reported settings")
                self.conn_badge_icon.set_from_icon_name(
                    "weather-overcast-symbolic" if self.uses_cloud else "network-wireless-symbolic"
                )

                self.temp_label.set_text(f"{format_degrees(st.temperature)}°")
                self.mode_status_label.set_text(mode_title(st.mode) if st.power else "Powered off")
                self.temp_down_btn.set_sensitive(self.can_control and st.temperature > 16.0)
                self.temp_up_btn.set_sensitive(self.can_control and st.temperature < 32.0)
                self.power_btn.set_label("Turn Off" if st.power else "Turn On")
                self.power_btn.set_sensitive(self.can_control)

                for key, btn in self.mode_buttons.items():
                    btn.set_active(st.mode == key)
                    btn.set_sensitive(self.can_control)

                standard_fan = st.fan in self.fan_buttons
                for key, btn in self.fan_buttons.items():
                    btn.set_active(st.fan == key)
                    btn.set_sensitive(self.can_control)
                self.extra_fan_btn.set_visible(not standard_fan)
                if not standard_fan:
                    self.extra_fan_btn.set_label(st.fan.capitalize())
                    self.extra_fan_btn.set_active(True)

                if st.swing is not None:
                    self.swing_switch_row.set_visible(True)
                    self.swing_na_row.set_visible(False)
                    self.swing_switch_row.set_active(st.swing)
                    self.swing_switch_row.set_sensitive(self.can_control)
                else:
                    self.swing_switch_row.set_visible(False)
                    self.swing_na_row.set_visible(True)

                if st.display is not None:
                    self.display_switch_row.set_visible(True)
                    self.display_na_row.set_visible(False)
                    self.display_switch_row.set_active(st.display)
                    self.display_switch_row.set_sensitive(self.can_control)
                else:
                    self.display_switch_row.set_visible(False)
                    self.display_na_row.set_visible(True)

                if st.ambient_temperature is not None:
                    self.ambient_row.set_subtitle(f"{format_degrees(st.ambient_temperature)} °C")
                else:
                    self.ambient_row.set_subtitle("Not reported")
            else:
                self.empty_group.set_visible(True)
                self.thermostat_group.set_visible(False)
                self.controls_group.set_visible(False)

            if self.error:
                self.error_label.set_text(self.error)
                self.error_refresh_btn.set_sensitive(not self.busy and self.device is not None)
                self.error_group.set_visible(True)
                self.confirm_group.set_visible(False)
            elif self.confirmation and not self.busy:
                self.confirm_row.set_title(self.confirmation)
                self.confirm_group.set_visible(True)
                self.error_group.set_visible(False)
            else:
                self.error_group.set_visible(False)
                self.confirm_group.set_visible(False)

            self.footer_spinner.set_visible(self.busy)
            if self.busy:
                self.footer_spinner.start()
            else:
                self.footer_spinner.stop()
            self.footer_icon.set_visible(not self.busy)
            self.footer_icon.set_from_icon_name(
                "emblem-ok-symbolic" if self.connected else "network-offline-symbolic"
            )
            self.footer_activity.set_text(self.activity)
            self.footer_time.set_text(
                f"Read {self.last_read.strftime('%H:%M:%S')}" if self.last_read else ""
            )
        finally:
            self._suppress_signals = False

        if self.setup_dialog is not None:
            self.setup_dialog.sync_from_window()


class TyphoonGtkApplication(Adw.Application):
    def __init__(self, *, background: bool = False):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        self.background = background
        self.window: TyphoonGtkWindow | None = None

    def do_startup(self):
        Adw.Application.do_startup(self)
        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        display = Gdk.Display.get_default()
        if display is not None and detect_desktop() == "kde" and BREEZE_ICON.is_file():
            # The desktop still determines branding if GTK was forced on Plasma.
            Gtk.IconTheme.get_for_display(display).add_search_path(str(BREEZE_ICON.parent))
            Gtk.Window.set_default_icon_name(BREEZE_ICON.stem)
        else:
            Gtk.Window.set_default_icon_name(APP_ID)
        if display is not None:
            Gtk.StyleContext.add_provider_for_display(
                display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )

        refresh_action = Gio.SimpleAction.new("refresh", None)
        refresh_action.connect("activate", lambda *_: self.window and self.window.refresh())
        self.add_action(refresh_action)
        self.set_accels_for_action("app.refresh", ["<Primary>r"])

        settings_action = Gio.SimpleAction.new("settings", None)
        settings_action.connect("activate", lambda *_: self.window and self.window.open_setup())
        self.add_action(settings_action)
        self.set_accels_for_action("app.settings", ["<Primary>comma"])

        quit_action = Gio.SimpleAction.new("quit", None)
        quit_action.connect("activate", lambda *_: self.quit())
        self.add_action(quit_action)
        self.set_accels_for_action("app.quit", ["<Primary>q"])

    def do_activate(self):
        if self.window is None:
            self.window = TyphoonGtkWindow(self)
        if not self.background:
            self.window.present()
        else:
            self.background = False


def run_gtk_app(*, background: bool = False) -> int:
    app = TyphoonGtkApplication(background=background)
    return int(app.run([]))

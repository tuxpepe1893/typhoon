"""Native KDE frontend for Typhoon using Qt 6 (PySide6 or PyQt6)."""

from datetime import datetime
import json
import threading

from .backend import (
    ACDevice,
    ACState,
    BackendError,
    HomeKitBridgeState,
    bundled_fonts_dir,
    format_degrees,
    generate_qr_matrix,
    mode_title,
    run_backend,
    state_matches,
)
from .desktop import APP_ID, BREEZE_ICON, detect_desktop
from .qt_compat import QtCore, QtGui, QtWidgets, Signal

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


class _AsyncBridge(QtCore.QObject):
    """Marshals background thread results cleanly back to the Qt main thread."""

    finished = Signal(object, object, object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.finished.connect(self._dispatch)

    def run(self, work, callback):
        def runner():
            try:
                res = work()
                self.finished.emit(callback, res, None)
            except Exception as exc:
                self.finished.emit(callback, None, exc)

        threading.Thread(target=runner, daemon=True).start()

    @staticmethod
    def _dispatch(callback, result, exc):
        callback(result, exc)


def _qr_pixmap(uri: str, scale: int = 8) -> QtGui.QPixmap | None:
    matrix = generate_qr_matrix(uri)
    if not matrix:
        return None
    rows = len(matrix)
    cols = len(matrix[0])
    img = QtGui.QImage(cols * scale, rows * scale, QtGui.QImage.Format.Format_RGB888)
    img.fill(QtGui.QColor(255, 255, 255))
    black = QtGui.QColor(0, 0, 0)
    painter = QtGui.QPainter(img)
    try:
        for r, row in enumerate(matrix):
            for c, dark in enumerate(row):
                if dark:
                    painter.fillRect(c * scale, r * scale, scale, scale, black)
    finally:
        painter.end()
    return QtGui.QPixmap.fromImage(img)


class SetupDialog(QtWidgets.QDialog):
    """Connection Settings modal dialog for Local Wi-Fi and Tornado Cloud."""

    def __init__(self, parent_window: "TyphoonQtWindow"):
        super().__init__(parent_window)
        self.parent_window = parent_window
        self.setWindowTitle("Connect your Tornado")
        self.setModal(True)
        self.resize(560, 640)

        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(20, 20, 20, 16)
        root.setSpacing(14)

        title = QtWidgets.QLabel("Connect your Tornado")
        title_font = title.font()
        title_font.setPointSize(title_font.pointSize() + 6)
        title_font.setBold(True)
        title.setFont(title_font)
        root.addWidget(title)

        subtitle = QtWidgets.QLabel("Use your existing Wi-Fi pairing or Tornado account.")
        subtitle.setEnabled(False)
        root.addWidget(subtitle)

        self.tabs = QtWidgets.QTabWidget()
        self._build_local_tab()
        self._build_cloud_tab()
        root.addWidget(self.tabs, 1)

        self.error_label = QtWidgets.QLabel("")
        self.error_label.setWordWrap(True)
        self.error_label.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        self.error_label.setStyleSheet("color: palette(link); font-weight: 500;")
        self.error_label.setVisible(False)
        root.addWidget(self.error_label)

        footer = QtWidgets.QHBoxLayout()
        self.progress = QtWidgets.QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setFixedWidth(90)
        self.progress.setFixedHeight(12)
        self.progress.setVisible(False)
        self.activity_label = QtWidgets.QLabel("")
        self.activity_label.setEnabled(False)
        self.close_btn = QtWidgets.QPushButton("Close")
        self.close_btn.clicked.connect(self.close)
        footer.addWidget(self.progress)
        footer.addWidget(self.activity_label, 1)
        footer.addWidget(self.close_btn)
        root.addLayout(footer)

        self.tabs.setCurrentIndex(1 if parent_window.uses_cloud else 0)
        self.sync_from_window()

    def closeEvent(self, event):
        if self.parent_window.busy:
            event.ignore()
            return
        self.password_edit.clear()
        self.parent_window.setup_dialog = None
        super().closeEvent(event)

    def _build_local_tab(self):
        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        container = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(container)
        layout.setSpacing(14)

        info = QtWidgets.QLabel(
            "Keep the air conditioner on its 2.4 GHz Wi-Fi. This computer must share the "
            "same local network (5 GHz is fine when bridged). Your Tornado WiFi 3 pairing "
            "stays in place. No password is needed for local control."
        )
        info.setWordWrap(True)
        layout.addWidget(info)

        self.discover_btn = QtWidgets.QPushButton(
            QtGui.QIcon.fromTheme("edit-find"), "Find Air Conditioner"
        )
        self.discover_btn.setMinimumHeight(36)
        self.discover_btn.clicked.connect(lambda: self.parent_window.discover())
        layout.addWidget(self.discover_btn)

        self.discovered_group = QtWidgets.QGroupBox("Discovered Air Conditioners")
        self.discovered_layout = QtWidgets.QVBoxLayout(self.discovered_group)
        self.discovered_group.setVisible(False)
        layout.addWidget(self.discovered_group)

        self.empty_local_group = QtWidgets.QGroupBox("Nothing Found Yet")
        empty_layout = QtWidgets.QVBoxLayout(self.empty_local_group)
        empty_msg = QtWidgets.QLabel(
            "Check whether Tornado WiFi 3 sees the unit online. Ensure your firewall allows "
            "local UDP discovery, and check that your router does not isolate Wi-Fi clients."
        )
        empty_msg.setWordWrap(True)
        empty_layout.addWidget(empty_msg)
        guide_link = QtWidgets.QLabel(
            '<a href="https://www.youtube.com/watch?v=UggjlfWnQ0k&t=90s">Watch Tornado\'s Wi-Fi pairing guide</a>'
        )
        guide_link.setOpenExternalLinks(True)
        empty_layout.addWidget(guide_link)
        self.empty_local_group.setVisible(False)
        layout.addWidget(self.empty_local_group)

        manual_group = QtWidgets.QGroupBox("Enter Device Details Manually")
        manual_form = QtWidgets.QFormLayout(manual_group)
        host_row = QtWidgets.QHBoxLayout()
        self.host_edit = QtWidgets.QLineEdit()
        self.host_edit.setPlaceholderText("192.168.1.50")
        self.host_edit.textChanged.connect(self._update_manual_buttons)
        self.find_ip_btn = QtWidgets.QPushButton("Find at IP")
        self.find_ip_btn.clicked.connect(lambda: self.parent_window.discover(self.host_edit.text().strip()))
        host_row.addWidget(self.host_edit, 1)
        host_row.addWidget(self.find_ip_btn)
        manual_form.addRow("IP Address:", host_row)

        self.mac_edit = QtWidgets.QLineEdit()
        self.mac_edit.setPlaceholderText("aa:bb:cc:dd:ee:ff")
        self.mac_edit.textChanged.connect(self._update_manual_buttons)
        manual_form.addRow("MAC Address:", self.mac_edit)

        self.name_edit = QtWidgets.QLineEdit("Tornado SMART-22X")
        manual_form.addRow("Device Name:", self.name_edit)

        self.manual_connect_btn = QtWidgets.QPushButton("Save and Connect")
        self.manual_connect_btn.clicked.connect(self._on_manual_connect)
        manual_form.addRow("", self.manual_connect_btn)
        layout.addWidget(manual_group)
        layout.addStretch(1)

        scroll.setWidget(container)
        self.tabs.addTab(scroll, QtGui.QIcon.fromTheme("network-wireless"), "Local Wi-Fi")

    def _build_cloud_tab(self):
        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        container = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(container)
        layout.setSpacing(14)

        info = QtWidgets.QLabel(
            "Connect with the same account you use in Tornado WiFi 3. Choose USA for accounts "
            "registered in Israel. Sessions are saved in Linux Secret Service (KWallet / GNOME Keyring); "
            "your password is never stored."
        )
        info.setWordWrap(True)
        layout.addWidget(info)

        form_group = QtWidgets.QGroupBox("Account Sign-In")
        form = QtWidgets.QFormLayout(form_group)
        self.email_edit = QtWidgets.QLineEdit()
        self.email_edit.setPlaceholderText("email@example.com")
        self.email_edit.textChanged.connect(self._update_cloud_buttons)
        form.addRow("Email:", self.email_edit)

        self.password_edit = QtWidgets.QLineEdit()
        self.password_edit.setEchoMode(QtWidgets.QLineEdit.EchoMode.Password)
        self.password_edit.textChanged.connect(self._update_cloud_buttons)
        form.addRow("Password:", self.password_edit)

        self.region_combo = QtWidgets.QComboBox()
        self.region_combo.addItem("USA (Israel)", "usa")
        self.region_combo.addItem("Europe", "eu")
        form.addRow("Region:", self.region_combo)

        btn_row = QtWidgets.QHBoxLayout()
        self.cloud_signin_btn = QtWidgets.QPushButton("Sign In")
        self.cloud_signin_btn.clicked.connect(self._on_cloud_signin)
        self.cloud_saved_btn = QtWidgets.QPushButton("Use Saved Session")
        self.cloud_saved_btn.clicked.connect(lambda: self.parent_window.list_cloud_devices())
        btn_row.addWidget(self.cloud_signin_btn)
        btn_row.addWidget(self.cloud_saved_btn)
        form.addRow("", btn_row)
        layout.addWidget(form_group)

        self.cloud_devices_group = QtWidgets.QGroupBox("Account Air Conditioners")
        self.cloud_devices_layout = QtWidgets.QVBoxLayout(self.cloud_devices_group)
        self.cloud_devices_group.setVisible(False)
        layout.addWidget(self.cloud_devices_group)

        self.cloud_signout_btn = QtWidgets.QPushButton("Sign Out and Remove Saved Session")
        self.cloud_signout_btn.clicked.connect(self._on_cloud_signout)
        self.cloud_signout_btn.setVisible(False)
        layout.addWidget(self.cloud_signout_btn)
        layout.addStretch(1)

        scroll.setWidget(container)
        self.tabs.addTab(scroll, QtGui.QIcon.fromTheme("weather-clouds"), "Tornado Account")

    def _on_manual_connect(self):
        host = self.host_edit.text().strip()
        mac = self.mac_edit.text().strip()
        name = self.name_edit.text().strip() or "Tornado air conditioner"
        if host and mac:
            self.parent_window.connect_device(ACDevice(host=host, mac=mac, name=name))

    def _on_cloud_signin(self):
        email = self.email_edit.text().strip()
        password = self.password_edit.text()
        self.password_edit.clear()
        region = str(self.region_combo.currentData())
        if email and password:
            self.parent_window.cloud_login(email, password, region)

    def _on_cloud_signout(self):
        self.password_edit.clear()
        self.parent_window.cloud_logout()

    def _update_manual_buttons(self):
        busy = self.parent_window.busy
        host = self.host_edit.text().strip()
        mac = self.mac_edit.text().strip()
        self.find_ip_btn.setEnabled(not busy and bool(host))
        self.manual_connect_btn.setEnabled(not busy and bool(host) and bool(mac))

    def _update_cloud_buttons(self):
        busy = self.parent_window.busy
        email = self.email_edit.text().strip()
        password = self.password_edit.text()
        self.cloud_signin_btn.setEnabled(not busy and bool(email) and bool(password))
        self.cloud_saved_btn.setEnabled(not busy)
        self.cloud_saved_btn.setText(
            "Refresh Account Devices" if self.parent_window.cloud_session_available else "Use Saved Session"
        )
        self.cloud_signout_btn.setEnabled(not busy)
        self.cloud_signout_btn.setVisible(self.parent_window.cloud_session_available)

    def _rebuild_device_list(self, group: QtWidgets.QGroupBox, layout: QtWidgets.QVBoxLayout, devices: list[ACDevice]):
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        for dev in devices:
            row_widget = QtWidgets.QWidget()
            row = QtWidgets.QHBoxLayout(row_widget)
            row.setContentsMargins(4, 4, 4, 4)
            info_col = QtWidgets.QVBoxLayout()
            name_lbl = QtWidgets.QLabel(dev.title)
            f = name_lbl.font()
            f.setBold(True)
            name_lbl.setFont(f)
            host_lbl = QtWidgets.QLabel(dev.host)
            host_lbl.setEnabled(False)
            info_col.addWidget(name_lbl)
            info_col.addWidget(host_lbl)
            row.addLayout(info_col, 1)
            btn = QtWidgets.QPushButton("Connect")
            btn.setEnabled(not self.parent_window.busy)
            btn.clicked.connect(lambda _checked=False, d=dev: self.parent_window.connect_device(d))
            row.addWidget(btn)
            layout.addWidget(row_widget)
        group.setVisible(bool(devices))

    def sync_from_window(self):
        win = self.parent_window
        busy = win.busy
        self.close_btn.setEnabled(not busy)
        self.discover_btn.setEnabled(not busy)
        self.email_edit.setEnabled(not busy)
        self.password_edit.setEnabled(not busy)
        self.region_combo.setEnabled(not busy)
        self._update_manual_buttons()
        self._update_cloud_buttons()

        self._rebuild_device_list(self.discovered_group, self.discovered_layout, win.discovered)
        self.empty_local_group.setVisible(win.has_searched and not win.discovered and not busy and win.error is None)
        self._rebuild_device_list(self.cloud_devices_group, self.cloud_devices_layout, win.cloud_devices)

        if win.error:
            self.error_label.setText(win.error)
            self.error_label.setVisible(True)
        else:
            self.error_label.setVisible(False)

        self.progress.setVisible(busy)
        self.activity_label.setText(win.activity)


class HomeKitPage(QtWidgets.QScrollArea):
    """Apple Home bridge status and pairing view for KDE/Qt6."""

    def __init__(self, parent_window: "TyphoonQtWindow"):
        super().__init__(parent_window)
        self.parent_window = parent_window
        self.bridge = parent_window.async_bridge
        self.status: HomeKitBridgeState | None = None
        self.busy = False
        self.error: str | None = None
        self.pairing_code: str | None = None
        self.pairing_uri: str | None = None

        self.setWidgetResizable(True)
        self.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        container = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(container)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(16)

        intro_group = QtWidgets.QGroupBox("Your Air Conditioner in Apple Home")
        intro_layout = QtWidgets.QVBoxLayout(intro_group)
        intro_text = QtWidgets.QLabel(
            "This computer can bridge your configured air conditioner to Apple Home. "
            "Keep this computer awake, signed in, and connected to the same network as the "
            "air conditioner. The bridge runs as a systemd user service when enabled."
        )
        intro_text.setWordWrap(True)
        intro_layout.addWidget(intro_text)
        layout.addWidget(intro_group)

        self.status_group = QtWidgets.QGroupBox("Bridge Status")
        form = QtWidgets.QFormLayout(self.status_group)
        self.lbl_service = QtWidgets.QLabel("")
        self.lbl_enabled = QtWidgets.QLabel("")
        self.lbl_ac = QtWidgets.QLabel("")
        self.lbl_paired = QtWidgets.QLabel("")
        self.lbl_device = QtWidgets.QLabel("")
        self.lbl_last_seen = QtWidgets.QLabel("")
        self.lbl_address = QtWidgets.QLabel("")
        form.addRow("Background service:", self.lbl_service)
        form.addRow("Start at sign-in:", self.lbl_enabled)
        form.addRow("Air conditioner:", self.lbl_ac)
        form.addRow("Apple Home:", self.lbl_paired)
        form.addRow("Device:", self.lbl_device)
        form.addRow("Last device read:", self.lbl_last_seen)
        form.addRow("Bridge address:", self.lbl_address)

        btn_row = QtWidgets.QHBoxLayout()
        self.enable_btn = QtWidgets.QPushButton("Enable Bridge")
        self.enable_btn.clicked.connect(lambda: self._request("enable"))
        self.disable_btn = QtWidgets.QPushButton("Disable Bridge")
        self.disable_btn.clicked.connect(self.disable)
        btn_row.addWidget(self.enable_btn)
        btn_row.addWidget(self.disable_btn)
        btn_row.addStretch(1)
        form.addRow("", btn_row)
        self.status_group.setVisible(False)
        layout.addWidget(self.status_group)

        self.pairing_group = QtWidgets.QGroupBox("Pair With Apple Home")
        pair_layout = QtWidgets.QVBoxLayout(self.pairing_group)
        pair_info = QtWidgets.QLabel(
            "On your iPhone or iPad, open Apple's Home app and choose Add Accessory. "
            "Scan the bridge's QR code here or enter its setup code."
        )
        pair_info.setWordWrap(True)
        pair_layout.addWidget(pair_info)

        self.show_pairing_btn = QtWidgets.QPushButton("Show Pairing Code")
        self.show_pairing_btn.clicked.connect(lambda: self._request("pairing"))
        pair_layout.addWidget(self.show_pairing_btn, alignment=QtCore.Qt.AlignmentFlag.AlignLeft)

        self.pairing_panel = QtWidgets.QWidget()
        panel_layout = QtWidgets.QVBoxLayout(self.pairing_panel)
        panel_layout.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.qr_label = QtWidgets.QLabel()
        self.qr_label.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.qr_label.setStyleSheet("background-color: white; padding: 14px; border-radius: 10px;")
        panel_layout.addWidget(self.qr_label, alignment=QtCore.Qt.AlignmentFlag.AlignCenter)

        self.code_label = QtWidgets.QLabel("")
        self.code_label.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        code_font = QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.SystemFont.FixedFont)
        code_font.setPointSize(20)
        code_font.setBold(True)
        self.code_label.setFont(code_font)
        panel_layout.addWidget(self.code_label, alignment=QtCore.Qt.AlignmentFlag.AlignCenter)

        hide_btn = QtWidgets.QPushButton("Hide Pairing Code")
        hide_btn.clicked.connect(self.hide_pairing)
        panel_layout.addWidget(hide_btn, alignment=QtCore.Qt.AlignmentFlag.AlignCenter)
        self.pairing_panel.setVisible(False)
        pair_layout.addWidget(self.pairing_panel)

        self.paired_note = QtWidgets.QLabel(
            "This bridge already has a Home pairing. Its pairing state is preserved when you disable or restart it."
        )
        self.paired_note.setWordWrap(True)
        self.paired_note.setEnabled(False)
        self.paired_note.setVisible(False)
        pair_layout.addWidget(self.paired_note)
        self.pairing_group.setVisible(False)
        layout.addWidget(self.pairing_group)

        self.error_group = QtWidgets.QGroupBox("Bridge Needs Attention")
        err_layout = QtWidgets.QVBoxLayout(self.error_group)
        self.error_label = QtWidgets.QLabel("")
        self.error_label.setWordWrap(True)
        self.error_label.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        err_layout.addWidget(self.error_label)
        self.error_group.setVisible(False)
        layout.addWidget(self.error_group)

        self.busy_label = QtWidgets.QLabel("Reading bridge status…")
        self.busy_label.setVisible(False)
        layout.addWidget(self.busy_label)
        layout.addStretch(1)

        self.setWidget(container)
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

        def done(result, exc):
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

        self.bridge.run(work, done)

    def _render(self):
        self.busy_label.setVisible(self.busy)
        self.error_group.setVisible(bool(self.error))
        if self.error:
            self.error_label.setText(self.error)

        st = self.status
        if st is None:
            self.status_group.setVisible(False)
            self.pairing_group.setVisible(False)
            return

        self.status_group.setVisible(True)
        self.status_group.setTitle("Bridge Status" if self.error is None else "Last Reported Bridge Status")
        self.lbl_service.setText("Running" if st.running else "Stopped")
        self.lbl_enabled.setText("Enabled" if st.enabled else "Disabled")
        self.lbl_ac.setText("Responding" if st.available else "No recent verified read")
        self.lbl_paired.setText("Paired" if st.paired else "Not paired")
        self.lbl_device.setText(st.device_name or "—")
        if st.last_seen is not None:
            self.lbl_last_seen.setText(datetime.fromtimestamp(st.last_seen).strftime("%b %d, %H:%M:%S"))
        else:
            self.lbl_last_seen.setText("—")
        self.lbl_address.setText(f"{st.address}:{st.port}" if st.address else "—")

        self.enable_btn.setVisible(not st.running or not st.enabled)
        self.enable_btn.setEnabled(not self.busy)
        self.disable_btn.setVisible(st.enabled or st.running)
        self.disable_btn.setEnabled(not self.busy)

        self.pairing_group.setVisible(True)
        self.paired_note.setVisible(st.paired)
        if self.pairing_code and self.pairing_uri:
            self.show_pairing_btn.setVisible(False)
            self.pairing_panel.setVisible(True)
            self.code_label.setText(self.pairing_code)
            pm = _qr_pixmap(self.pairing_uri)
            if pm is not None:
                self.qr_label.setPixmap(
                    pm.scaled(200, 200, QtCore.Qt.AspectRatioMode.KeepAspectRatio, QtCore.Qt.TransformationMode.FastTransformation)
                )
                self.qr_label.setVisible(True)
            else:
                self.qr_label.setVisible(False)
        else:
            self.show_pairing_btn.setVisible(True)
            self.show_pairing_btn.setEnabled(not self.busy and st.configured)
            self.pairing_panel.setVisible(False)


class TyphoonQtWindow(QtWidgets.QMainWindow):
    """Main KDE / Qt6 window for Typhoon."""

    def __init__(self, app: QtWidgets.QApplication):
        super().__init__()
        self.app = app
        self.async_bridge = _AsyncBridge(self)
        self.setWindowTitle("Typhoon")
        self.resize(880, 740)
        self.setMinimumSize(720, 600)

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

        self._build_toolbar()
        self._build_body()
        self._build_tray()
        self._start_controller()

        self._climate_timer = QtCore.QTimer(self)
        self._climate_timer.timeout.connect(self._periodic_climate_refresh)
        self._climate_timer.start(30_000)

        self._homekit_timer = QtCore.QTimer(self)
        self._homekit_timer.timeout.connect(self._periodic_homekit_refresh)
        self._homekit_timer.start(5_000)

    @property
    def can_control(self) -> bool:
        return (
            self.connected
            and not self.busy
            and self.state is not None
            and self.device is not None
            and self.device.control_identity is not None
        )

    @property
    def uses_cloud(self) -> bool:
        return self.device is not None and self.device.is_cloud

    def _build_toolbar(self):
        toolbar = self.addToolBar("Main")
        toolbar.setMovable(False)
        toolbar.setToolButtonStyle(QtCore.Qt.ToolButtonStyle.ToolButtonTextBesideIcon)

        self.refresh_action = QtGui.QAction(QtGui.QIcon.fromTheme("view-refresh"), "Refresh", self)
        self.refresh_action.setShortcut(QtGui.QKeySequence("Ctrl+R"))
        self.refresh_action.triggered.connect(self._on_refresh_triggered)
        toolbar.addAction(self.refresh_action)

        self.settings_action = QtGui.QAction(QtGui.QIcon.fromTheme("configure"), "Connection Settings…", self)
        self.settings_action.setShortcut(QtGui.QKeySequence("Ctrl+,"))
        self.settings_action.triggered.connect(self.open_setup)
        toolbar.addAction(self.settings_action)

        quit_shortcut = QtGui.QShortcut(QtGui.QKeySequence("Ctrl+Q"), self)
        quit_shortcut.activated.connect(self.app.quit)

    def _build_body(self):
        central = QtWidgets.QWidget()
        root = QtWidgets.QHBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Sidebar
        sidebar_frame = QtWidgets.QFrame()
        sidebar_frame.setFixedWidth(230)
        sidebar_frame.setFrameShape(QtWidgets.QFrame.Shape.StyledPanel)
        sidebar_layout = QtWidgets.QVBoxLayout(sidebar_frame)
        sidebar_layout.setContentsMargins(10, 14, 10, 12)
        sidebar_layout.setSpacing(8)

        brand = QtWidgets.QLabel("Typhoon")
        brand_font = brand.font()
        brand_font.setPointSize(brand_font.pointSize() + 4)
        brand_font.setBold(True)
        brand.setFont(brand_font)
        sidebar_layout.addWidget(brand)

        self.nav_list = QtWidgets.QListWidget()
        self.nav_list.setIconSize(QtCore.QSize(20, 20))
        self.nav_list.setSpacing(2)
        item_climate = QtWidgets.QListWidgetItem(
            QtGui.QIcon.fromTheme("weather-windy"), "Air Conditioner"
        )
        item_climate.setData(QtCore.Qt.ItemDataRole.UserRole, "climate")
        item_home = QtWidgets.QListWidgetItem(QtGui.QIcon.fromTheme("go-home"), "Apple Home")
        item_home.setData(QtCore.Qt.ItemDataRole.UserRole, "home")
        self.nav_list.addItem(item_climate)
        self.nav_list.addItem(item_home)
        self.nav_list.setCurrentRow(0)
        self.nav_list.currentRowChanged.connect(self._on_nav_changed)
        sidebar_layout.addWidget(self.nav_list, 1)

        self.sidebar_settings_btn = QtWidgets.QPushButton(
            QtGui.QIcon.fromTheme("configure"), "Connection Settings…"
        )
        self.sidebar_settings_btn.setFlat(True)
        self.sidebar_settings_btn.clicked.connect(self.open_setup)
        sidebar_layout.addWidget(self.sidebar_settings_btn)
        root.addWidget(sidebar_frame)

        # Right side: stacked pages + persistent footer
        right_col = QtWidgets.QVBoxLayout()
        right_col.setContentsMargins(0, 0, 0, 0)
        right_col.setSpacing(0)

        self.pages = QtWidgets.QStackedWidget()
        self.climate_scroll = self._build_climate_page()
        self.homekit_page = HomeKitPage(self)
        self.pages.addWidget(self.climate_scroll)
        self.pages.addWidget(self.homekit_page)
        right_col.addWidget(self.pages, 1)

        # Persistent bottom footer
        footer_frame = QtWidgets.QFrame()
        footer_frame.setFrameShape(QtWidgets.QFrame.Shape.HLine)
        right_col.addWidget(footer_frame)

        footer = QtWidgets.QWidget()
        footer_layout = QtWidgets.QHBoxLayout(footer)
        footer_layout.setContentsMargins(16, 8, 16, 8)
        footer_layout.setSpacing(8)
        self.footer_progress = QtWidgets.QProgressBar()
        self.footer_progress.setRange(0, 0)
        self.footer_progress.setFixedWidth(70)
        self.footer_progress.setFixedHeight(10)
        self.footer_progress.setVisible(False)
        self.footer_activity = QtWidgets.QLabel(self.activity)
        self.footer_activity.setEnabled(False)
        self.footer_time = QtWidgets.QLabel("")
        self.footer_time.setEnabled(False)
        footer_layout.addWidget(self.footer_progress)
        footer_layout.addWidget(self.footer_activity, 1)
        footer_layout.addWidget(self.footer_time)
        right_col.addWidget(footer)

        root.addLayout(right_col, 1)
        self.setCentralWidget(central)

    def _build_climate_page(self) -> QtWidgets.QScrollArea:
        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        container = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(container)
        layout.setContentsMargins(28, 24, 28, 24)
        layout.setSpacing(18)

        # Empty state
        self.empty_group = QtWidgets.QGroupBox()
        empty_layout = QtWidgets.QVBoxLayout(self.empty_group)
        empty_layout.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        empty_layout.setSpacing(12)
        empty_layout.setContentsMargins(24, 36, 24, 36)
        empty_title = QtWidgets.QLabel("Connect Your Air Conditioner")
        ef = empty_title.font()
        ef.setPointSize(ef.pointSize() + 5)
        ef.setBold(True)
        empty_title.setFont(ef)
        empty_desc = QtWidgets.QLabel(
            "Use your existing Wi-Fi pairing or Tornado account to control temperature, power, and airflow."
        )
        empty_desc.setWordWrap(True)
        empty_desc.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        empty_desc.setEnabled(False)
        self.empty_connect_btn = QtWidgets.QPushButton("Connect")
        self.empty_connect_btn.setMinimumWidth(140)
        self.empty_connect_btn.setMinimumHeight(36)
        self.empty_connect_btn.clicked.connect(self.open_setup)
        empty_layout.addWidget(empty_title, alignment=QtCore.Qt.AlignmentFlag.AlignCenter)
        empty_layout.addWidget(empty_desc)
        empty_layout.addWidget(self.empty_connect_btn, alignment=QtCore.Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.empty_group)

        # Thermostat card
        self.thermostat_group = QtWidgets.QGroupBox()
        thermo_layout = QtWidgets.QVBoxLayout(self.thermostat_group)
        thermo_layout.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        thermo_layout.setSpacing(12)
        thermo_layout.setContentsMargins(20, 20, 20, 20)

        self.conn_badge = QtWidgets.QLabel("Last reported settings")
        self.conn_badge.setEnabled(False)
        thermo_layout.addWidget(self.conn_badge, alignment=QtCore.Qt.AlignmentFlag.AlignCenter)

        self.temp_label = QtWidgets.QLabel("24°")
        tf = self.temp_label.font()
        tf.setPointSize(56)
        tf.setWeight(QtGui.QFont.Weight.Light)
        self.temp_label.setFont(tf)
        thermo_layout.addWidget(self.temp_label, alignment=QtCore.Qt.AlignmentFlag.AlignCenter)

        self.mode_status_label = QtWidgets.QLabel("Powered off")
        mf = self.mode_status_label.font()
        mf.setPointSize(mf.pointSize() + 3)
        self.mode_status_label.setFont(mf)
        self.mode_status_label.setEnabled(False)
        thermo_layout.addWidget(self.mode_status_label, alignment=QtCore.Qt.AlignmentFlag.AlignCenter)

        stepper_row = QtWidgets.QHBoxLayout()
        stepper_row.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.temp_down_btn = QtWidgets.QPushButton("−")
        self.temp_down_btn.setFixedSize(40, 36)
        self.temp_down_btn.clicked.connect(lambda: self._step_temperature(-0.5))
        step_lbl = QtWidgets.QLabel("Set temperature")
        step_lbl.setEnabled(False)
        self.temp_up_btn = QtWidgets.QPushButton("+")
        self.temp_up_btn.setFixedSize(40, 36)
        self.temp_up_btn.clicked.connect(lambda: self._step_temperature(0.5))
        stepper_row.addWidget(self.temp_down_btn)
        stepper_row.addWidget(step_lbl)
        stepper_row.addWidget(self.temp_up_btn)
        thermo_layout.addLayout(stepper_row)

        self.power_btn = QtWidgets.QPushButton(QtGui.QIcon.fromTheme("system-shutdown"), "Turn On")
        self.power_btn.setMinimumWidth(150)
        self.power_btn.setMinimumHeight(38)
        self.power_btn.clicked.connect(self._on_power_clicked)
        thermo_layout.addWidget(self.power_btn, alignment=QtCore.Qt.AlignmentFlag.AlignCenter)
        self.thermostat_group.setVisible(False)
        layout.addWidget(self.thermostat_group)

        # Climate controls card
        self.controls_group = QtWidgets.QGroupBox("Climate")
        controls_form = QtWidgets.QFormLayout(self.controls_group)
        controls_form.setSpacing(12)

        mode_row = QtWidgets.QHBoxLayout()
        mode_row.setSpacing(4)
        self.mode_group = QtWidgets.QButtonGroup(self)
        self.mode_group.setExclusive(True)
        self.mode_buttons: dict[str, QtWidgets.QPushButton] = {}
        for key, label in MODES:
            btn = QtWidgets.QPushButton(label)
            btn.setCheckable(True)
            btn.clicked.connect(lambda _c=False, k=key: self._on_mode_clicked(k))
            self.mode_group.addButton(btn)
            mode_row.addWidget(btn)
            self.mode_buttons[key] = btn
        controls_form.addRow("Mode:", mode_row)

        fan_row = QtWidgets.QHBoxLayout()
        fan_row.setSpacing(4)
        self.fan_group = QtWidgets.QButtonGroup(self)
        self.fan_group.setExclusive(True)
        self.fan_buttons: dict[str, QtWidgets.QPushButton] = {}
        for key, label in FANS:
            btn = QtWidgets.QPushButton(label)
            btn.setCheckable(True)
            btn.clicked.connect(lambda _c=False, k=key: self._on_fan_clicked(k))
            self.fan_group.addButton(btn)
            fan_row.addWidget(btn)
            self.fan_buttons[key] = btn
        self.extra_fan_btn = QtWidgets.QPushButton("")
        self.extra_fan_btn.setCheckable(True)
        self.extra_fan_btn.setEnabled(False)
        self.extra_fan_btn.setVisible(False)
        self.fan_group.addButton(self.extra_fan_btn)
        fan_row.addWidget(self.extra_fan_btn)
        controls_form.addRow("Fan speed:", fan_row)

        swing_holder = QtWidgets.QHBoxLayout()
        self.swing_check = QtWidgets.QCheckBox("Enabled")
        self.swing_check.toggled.connect(self._on_swing_toggled)
        self.swing_na = QtWidgets.QLabel("Not reported")
        self.swing_na.setEnabled(False)
        self.swing_na.setVisible(False)
        swing_holder.addWidget(self.swing_check)
        swing_holder.addWidget(self.swing_na)
        swing_holder.addStretch(1)
        controls_form.addRow("Swing:", swing_holder)

        display_holder = QtWidgets.QHBoxLayout()
        self.display_check = QtWidgets.QCheckBox("Visible")
        self.display_check.toggled.connect(self._on_display_toggled)
        self.display_na = QtWidgets.QLabel("Not reported")
        self.display_na.setEnabled(False)
        self.display_na.setVisible(False)
        display_holder.addWidget(self.display_check)
        display_holder.addWidget(self.display_na)
        display_holder.addStretch(1)
        controls_form.addRow("Unit display:", display_holder)

        self.ambient_label = QtWidgets.QLabel("Not reported")
        controls_form.addRow("Room temperature:", self.ambient_label)

        self.controls_group.setVisible(False)
        layout.addWidget(self.controls_group)

        # Error card
        self.error_group = QtWidgets.QGroupBox("Connection Needs Attention")
        err_layout = QtWidgets.QVBoxLayout(self.error_group)
        self.error_label = QtWidgets.QLabel("")
        self.error_label.setWordWrap(True)
        self.error_label.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        err_layout.addWidget(self.error_label)
        self.error_refresh_btn = QtWidgets.QPushButton("Refresh")
        self.error_refresh_btn.clicked.connect(self.refresh)
        err_layout.addWidget(self.error_refresh_btn, alignment=QtCore.Qt.AlignmentFlag.AlignLeft)
        self.error_group.setVisible(False)
        layout.addWidget(self.error_group)

        # Confirmation label
        self.confirm_label = QtWidgets.QLabel("")
        self.confirm_label.setEnabled(False)
        self.confirm_label.setVisible(False)
        layout.addWidget(self.confirm_label)

        layout.addStretch(1)
        scroll.setWidget(container)
        return scroll

    def _build_tray(self):
        self.tray: QtWidgets.QSystemTrayIcon | None = None
        if not QtWidgets.QSystemTrayIcon.isSystemTrayAvailable():
            return
        icon = self.app.windowIcon()
        if icon.isNull():
            icon = QtGui.QIcon.fromTheme("weather-windy")
        if icon.isNull():
            icon = self.style().standardIcon(QtWidgets.QStyle.StandardPixmap.SP_ComputerIcon)
        self.tray = QtWidgets.QSystemTrayIcon(icon, self)
        self.tray.setToolTip("Typhoon")

        menu = QtWidgets.QMenu(self)
        self.tray_title_action = menu.addAction("Typhoon")
        self.tray_title_action.setEnabled(False)
        self.tray_state_action = menu.addAction("")
        self.tray_state_action.setEnabled(False)
        self.tray_state_action.setVisible(False)
        self.tray_power_action = menu.addAction("Turn On")
        self.tray_power_action.triggered.connect(self._on_power_clicked)
        self.tray_power_action.setVisible(False)
        menu.addSeparator()
        open_act = menu.addAction("Open Typhoon")
        open_act.triggered.connect(self._show_and_raise)
        self.tray_refresh_action = menu.addAction("Refresh State")
        self.tray_refresh_action.triggered.connect(self.refresh)
        menu.addSeparator()
        quit_act = menu.addAction("Quit Typhoon")
        quit_act.triggered.connect(self.app.quit)

        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()

    def _show_and_raise(self):
        self.show()
        self.raise_()
        self.activateWindow()

    def _on_tray_activated(self, reason):
        if reason == QtWidgets.QSystemTrayIcon.ActivationReason.Trigger:
            self._show_and_raise()

    def _on_nav_changed(self, row: int):
        item = self.nav_list.item(row)
        if item is None:
            return
        tag = item.data(QtCore.Qt.ItemDataRole.UserRole)
        if self._active_page == "home" and tag != "home":
            self.homekit_page.hide_pairing()
        self._active_page = tag
        self.pages.setCurrentIndex(0 if tag == "climate" else 1)
        if tag == "home":
            self.homekit_page.refresh()

    def _on_refresh_triggered(self):
        if self._active_page == "home":
            self.homekit_page.refresh()
        else:
            self.refresh()

    def open_setup(self):
        if self.busy:
            return
        if self.setup_dialog is None:
            self.setup_dialog = SetupDialog(self)
            self.setup_dialog.show()
        else:
            self.setup_dialog.raise_()
            self.setup_dialog.activateWindow()

    def _periodic_climate_refresh(self):
        if self.setup_dialog is None and self.device is not None and not self.busy:
            self.refresh()

    def _periodic_homekit_refresh(self):
        if self._active_page == "home" and self.homekit_page.pairing_code is None and not self.homekit_page.busy:
            self.homekit_page.refresh()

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

        self.async_bridge.run(work, done)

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

        self.async_bridge.run(lambda: run_backend(["status"]), done)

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

        self.async_bridge.run(lambda: run_backend(args), done)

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

        self.async_bridge.run(work, done)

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

        self.async_bridge.run(lambda: run_backend(["cloud-login", "--stdin"], input_data=payload), done)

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

        self.async_bridge.run(lambda: run_backend(["cloud-devices"]), done)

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

        self.async_bridge.run(lambda: run_backend(["cloud-logout"]), done)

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

        self.async_bridge.run(work, done)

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

    def _on_power_clicked(self):
        if self.can_control and self.state is not None:
            self.set_setting("power", "off" if self.state.power else "on")

    def _on_mode_clicked(self, key: str):
        if self._suppress_signals:
            return
        if self.can_control and self.state is not None and self.state.mode != key:
            self.set_setting("mode", key)

    def _on_fan_clicked(self, key: str):
        if self._suppress_signals:
            return
        if self.can_control and self.state is not None and self.state.fan != key:
            self.set_setting("fan", key)

    def _on_swing_toggled(self, checked: bool):
        if self._suppress_signals:
            return
        if self.can_control and self.state is not None and self.state.swing is not None:
            if checked != self.state.swing:
                self.set_setting("swing", "on" if checked else "off")

    def _on_display_toggled(self, checked: bool):
        if self._suppress_signals:
            return
        if self.can_control and self.state is not None and self.state.display is not None:
            if checked != self.state.display:
                self.set_setting("display", "on" if checked else "off")

    def _render(self):
        self._suppress_signals = True
        try:
            self.setWindowTitle(f"Typhoon — {self.device.title}" if self.device else "Typhoon")
            self.refresh_action.setEnabled(not self.busy and (self.device is not None or self._active_page == "home"))
            self.settings_action.setEnabled(not self.busy)
            self.sidebar_settings_btn.setEnabled(not self.busy)
            self.empty_connect_btn.setEnabled(not self.busy)

            if self.state is not None:
                st = self.state
                self.empty_group.setVisible(False)
                self.thermostat_group.setVisible(True)
                self.controls_group.setVisible(True)

                if self.connected:
                    self.conn_badge.setText(
                        "Connected through Tornado cloud" if self.uses_cloud else "Connected over Wi-Fi"
                    )
                else:
                    self.conn_badge.setText("Last reported settings")
                self.temp_label.setText(f"{format_degrees(st.temperature)}°")
                self.mode_status_label.setText(mode_title(st.mode) if st.power else "Powered off")
                self.temp_down_btn.setEnabled(self.can_control and st.temperature > 16.0)
                self.temp_up_btn.setEnabled(self.can_control and st.temperature < 32.0)
                self.power_btn.setText("Turn Off" if st.power else "Turn On")
                self.power_btn.setEnabled(self.can_control)

                for key, btn in self.mode_buttons.items():
                    btn.setChecked(st.mode == key)
                    btn.setEnabled(self.can_control)

                standard_fan = st.fan in self.fan_buttons
                for key, btn in self.fan_buttons.items():
                    btn.setChecked(st.fan == key)
                    btn.setEnabled(self.can_control)
                self.extra_fan_btn.setVisible(not standard_fan)
                if not standard_fan:
                    self.extra_fan_btn.setText(st.fan.capitalize())
                    self.extra_fan_btn.setChecked(True)

                if st.swing is not None:
                    self.swing_check.setVisible(True)
                    self.swing_na.setVisible(False)
                    self.swing_check.setChecked(st.swing)
                    self.swing_check.setEnabled(self.can_control)
                else:
                    self.swing_check.setVisible(False)
                    self.swing_na.setVisible(True)

                if st.display is not None:
                    self.display_check.setVisible(True)
                    self.display_na.setVisible(False)
                    self.display_check.setChecked(st.display)
                    self.display_check.setEnabled(self.can_control)
                else:
                    self.display_check.setVisible(False)
                    self.display_na.setVisible(True)

                if st.ambient_temperature is not None:
                    self.ambient_label.setText(f"{format_degrees(st.ambient_temperature)} °C")
                else:
                    self.ambient_label.setText("Not reported")
            else:
                self.empty_group.setVisible(True)
                self.thermostat_group.setVisible(False)
                self.controls_group.setVisible(False)

            if self.error:
                self.error_label.setText(self.error)
                self.error_refresh_btn.setEnabled(not self.busy and self.device is not None)
                self.error_group.setVisible(True)
                self.confirm_label.setVisible(False)
            elif self.confirmation and not self.busy:
                self.confirm_label.setText(f"✓ {self.confirmation}")
                self.confirm_label.setVisible(True)
                self.error_group.setVisible(False)
            else:
                self.error_group.setVisible(False)
                self.confirm_label.setVisible(False)

            self.footer_progress.setVisible(self.busy)
            self.footer_activity.setText(self.activity)
            self.footer_time.setText(
                f"Read {self.last_read.strftime('%H:%M:%S')}" if self.last_read else ""
            )

            if self.tray is not None:
                self.tray_title_action.setText(self.device.title if self.device else "Typhoon")
                self.tray_refresh_action.setEnabled(not self.busy and self.device is not None)
                if self.state is not None:
                    st = self.state
                    summary = f"{format_degrees(st.temperature)}°C · {mode_title(st.mode) if st.power else 'Off'}"
                    self.tray_state_action.setText(summary)
                    self.tray_state_action.setVisible(True)
                    self.tray_power_action.setText("Turn Off" if st.power else "Turn On")
                    self.tray_power_action.setEnabled(self.can_control)
                    self.tray_power_action.setVisible(True)
                else:
                    self.tray_state_action.setVisible(False)
                    self.tray_power_action.setVisible(False)
        finally:
            self._suppress_signals = False

        if self.setup_dialog is not None:
            self.setup_dialog.sync_from_window()


def run_qt_app(*, background: bool = False) -> int:
    app = QtWidgets.QApplication([])
    app.setApplicationName("Typhoon")
    app.setDesktopFileName(APP_ID)
    if detect_desktop() == "kde" and BREEZE_ICON.is_file():
        app_icon = QtGui.QIcon(str(BREEZE_ICON))
    else:
        app_icon = QtGui.QIcon.fromTheme(APP_ID)
    if not app_icon.isNull():
        app.setWindowIcon(app_icon)

    fonts_dir = bundled_fonts_dir()
    if fonts_dir is not None:
        for font_file in sorted(fonts_dir.glob("*.ttf")):
            QtGui.QFontDatabase.addApplicationFont(str(font_file))

    window = TyphoonQtWindow(app)
    if not background or window.tray is None:
        window.show()
    return int(app.exec())

using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Net.Http;
using System.Net.WebSockets;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Controls.Primitives;
using System.Windows.Input;
using System.Windows.Interop;
using System.Windows.Media;
using System.Windows.Media.Effects;
using System.Windows.Shell;
using System.Windows.Shapes;
using WinForms = System.Windows.Forms;

namespace AgentCollabHud
{
    internal static class Native
    {
        public const int GWL_EXSTYLE = -20;
        public const int WS_EX_LAYERED = 0x00080000;
        public const int WS_EX_TRANSPARENT = 0x00000020;
        public const int WS_EX_TOOLWINDOW = 0x00000080;

        public const int DWMWA_USE_IMMERSIVE_DARK_MODE = 20;
        public const int DWMWA_WINDOW_CORNER_PREFERENCE = 33;
        public const int DWMWA_BORDER_COLOR = 34;

        public const int DWMWCP_ROUND = 2;

        public const int WCA_ACCENT_POLICY = 19;
        public const int ACCENT_ENABLE_ACRYLICBLURBEHIND = 4;

        public const int WM_HOTKEY = 0x0312;
        public const uint MOD_ALT = 0x0001;
        public const uint MOD_CONTROL = 0x0002;
        public const uint VK_H = 0x48;

        [StructLayout(LayoutKind.Sequential)]
        public struct AccentPolicy
        {
            public int AccentState;
            public int AccentFlags;
            public uint GradientColor;
            public int AnimationId;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct WindowCompositionAttributeData
        {
            public int Attribute;
            public IntPtr Data;
            public int SizeOfData;
        }

        [DllImport("dwmapi.dll")]
        public static extern int DwmSetWindowAttribute(IntPtr hwnd, int attr, ref int attrValue, int attrSize);

        [DllImport("user32.dll")]
        public static extern int SetWindowCompositionAttribute(IntPtr hwnd, ref WindowCompositionAttributeData data);

        [DllImport("user32.dll")]
        public static extern int GetWindowLong(IntPtr hwnd, int nIndex);

        [DllImport("user32.dll")]
        public static extern int SetWindowLong(IntPtr hwnd, int nIndex, int dwNewLong);

        [DllImport("user32.dll")]
        public static extern bool RegisterHotKey(IntPtr hWnd, int id, uint fsModifiers, uint vk);

        [DllImport("user32.dll")]
        public static extern bool UnregisterHotKey(IntPtr hWnd, int id);
    }

    public sealed class HudWindow : Window
    {
        private readonly string _baseUrl;
        private readonly string _prefsPath;
        private readonly HttpClient _http = new HttpClient();
        private readonly JavaScriptSerializer _json = new JavaScriptSerializer();
        private readonly CancellationTokenSource _cts = new CancellationTokenSource();

        private IntPtr _hwnd = IntPtr.Zero;
        private WinForms.NotifyIcon _trayIcon;
        private WinForms.ToolStripMenuItem _trayToggleItem;
        private WinForms.ToolStripMenuItem _trayPassItem;

        private Border _rootBorder;
        private Border _headerBorder;
        private Ellipse _statusDot;
        private TextBlock _titleText;
        private TextBlock _headlineText;
        private TextBlock _subText;
        private Button _playPauseBtn;
        private Button _expandBtn;
        private Button _passBtn;
        private StackPanel _expandedPanel;
        private ComboBox _roomCombo;
        private Slider _opacitySlider;
        private TextBlock _opacityLabel;
        private StackPanel _messagesPanel;
        private TextBox _interjectBox;

        private bool _expanded = false;
        private bool _clickThrough = false;
        private bool _smokeMode = false;
        private double _bgOpacity = 0.18; // Airy Pogget-like translucent acrylic tint
        private string _currentRoomId = null;
        private string _currentState = "idle";
        private bool _suppressRoomSelection = false;
        private List<Dictionary<string, object>> _roomsCache = new List<Dictionary<string, object>>();
        private Dictionary<string, object> _detailCache = null;

        public HudWindow(string baseUrl, string prefsPath, bool smokeMode = false)
        {
            _baseUrl = baseUrl.TrimEnd('/');
            _prefsPath = prefsPath;
            _smokeMode = smokeMode;
            _http.Timeout = TimeSpan.FromSeconds(4);

            Title = "Agent Collab HUD";
            WindowStyle = WindowStyle.None;
            ResizeMode = ResizeMode.NoResize;
            AllowsTransparency = false;
            Topmost = true;
            ShowInTaskbar = false;
            Background = System.Windows.Media.Brushes.Transparent;
            UseLayoutRounding = true;
            SnapsToDevicePixels = true;

            WindowChrome chrome = new WindowChrome();
            chrome.GlassFrameThickness = new Thickness(-1);
            chrome.CaptionHeight = 0;
            chrome.ResizeBorderThickness = new Thickness(0);
            chrome.CornerRadius = new CornerRadius(12);
            WindowChrome.SetWindowChrome(this, chrome);

            LoadPrefs();
            BuildUi();
            ApplyWindowSizeAndPosition();
            InitTrayIcon();

            SourceInitialized += OnSourceInitializedHandler;
            Loaded += OnLoadedHandler;
            Closing += OnClosingHandler;
        }

        private void LoadPrefs()
        {
            if (!File.Exists(_prefsPath)) return;
            try
            {
                string raw = File.ReadAllText(_prefsPath, Encoding.UTF8);
                Dictionary<string, object> p = _json.Deserialize<Dictionary<string, object>>(raw);
                if (p == null) return;
                if (p.ContainsKey("expanded") && p["expanded"] is bool) _expanded = (bool)p["expanded"];
                if (p.ContainsKey("glass_opacity")) _bgOpacity = Math.Max(0.05, Math.Min(0.85, Convert.ToDouble(p["glass_opacity"])));
                if (p.ContainsKey("room_id") && p["room_id"] != null) _currentRoomId = p["room_id"].ToString();
                if (p.ContainsKey("x") && p.ContainsKey("y"))
                {
                    WindowStartupLocation = WindowStartupLocation.Manual;
                    Left = Convert.ToDouble(p["x"]);
                    Top = Convert.ToDouble(p["y"]);
                }
            }
            catch { }
        }

        private void SavePrefs()
        {
            try
            {
                string dir = System.IO.Path.GetDirectoryName(_prefsPath);
                if (!string.IsNullOrEmpty(dir)) Directory.CreateDirectory(dir);
                Dictionary<string, object> p = new Dictionary<string, object>();
                p["x"] = Left;
                p["y"] = Top;
                p["expanded"] = _expanded;
                p["glass_opacity"] = _bgOpacity;
                p["room_id"] = _currentRoomId;
                File.WriteAllText(_prefsPath, _json.Serialize(p), Encoding.UTF8);
            }
            catch { }
        }

        private void ApplyWindowSizeAndPosition()
        {
            Width = _expanded ? 492 : 472;
            Height = _expanded ? 465 : 92;
            if (WindowStartupLocation != WindowStartupLocation.Manual)
            {
                Rect area = SystemParameters.WorkArea;
                Left = Math.Max(16, area.Right - Width - 22);
                Top = Math.Max(16, area.Bottom - Height - 22);
                WindowStartupLocation = WindowStartupLocation.Manual;
            }
        }

        private System.Windows.Media.Brush MakeBgBrush(double alpha)
        {
            // Keep WPF layer ultra-light because Win32 AccentPolicy already renders the frosted tint.
            byte a = (byte)Math.Max(4, Math.Min(120, (int)Math.Round(alpha * 70.0)));
            return new SolidColorBrush(System.Windows.Media.Color.FromArgb(a, 14, 20, 34));
        }

        private System.Windows.Media.Brush MakeHeaderBrush(double alpha)
        {
            double headerAlpha = Math.Max(0.06, Math.Min(0.26, alpha * 0.45));
            byte a = (byte)Math.Round(headerAlpha * 255.0);
            return new SolidColorBrush(System.Windows.Media.Color.FromArgb(a, 255, 255, 255));
        }

        private int ApplyAcrylicTint(double alpha)
        {
            if (_hwnd == IntPtr.Zero) return 0;
            // AABBGGRR: alpha >= 8 required so Windows Acrylic never falls back to black.
            uint a = (uint)Math.Max(10, Math.Min(230, (int)Math.Round(alpha * 255.0)));
            uint abgr = (a << 24) | 0x00261812; // subtle deep cool tint (#121826)
            Native.AccentPolicy accent = new Native.AccentPolicy();
            accent.AccentState = Native.ACCENT_ENABLE_ACRYLICBLURBEHIND;
            accent.AccentFlags = 2;
            accent.GradientColor = abgr;
            int size = Marshal.SizeOf(typeof(Native.AccentPolicy));
            IntPtr ptr = Marshal.AllocHGlobal(size);
            try
            {
                Marshal.StructureToPtr(accent, ptr, false);
                Native.WindowCompositionAttributeData data = new Native.WindowCompositionAttributeData();
                data.Attribute = Native.WCA_ACCENT_POLICY;
                data.SizeOfData = size;
                data.Data = ptr;
                return Native.SetWindowCompositionAttribute(_hwnd, ref data);
            }
            finally
            {
                Marshal.FreeHGlobal(ptr);
            }
        }

        private DropShadowEffect MakeTextShadow()
        {
            DropShadowEffect fx = new DropShadowEffect();
            fx.Color = Colors.Black;
            fx.BlurRadius = 5;
            fx.ShadowDepth = 1;
            fx.Opacity = 0.85;
            return fx;
        }

        private Button MakePillButton(string text, string tooltip, RoutedEventHandler onClick, bool danger = false)
        {
            Button btn = new Button();
            btn.Content = text;
            btn.ToolTip = tooltip;
            btn.FontFamily = new System.Windows.Media.FontFamily("Microsoft YaHei UI, Segoe UI");
            btn.FontSize = 11;
            btn.Foreground = danger
                ? new SolidColorBrush(System.Windows.Media.Color.FromRgb(252, 165, 165))
                : new SolidColorBrush(System.Windows.Media.Color.FromRgb(235, 242, 252));
            btn.Cursor = Cursors.Hand;
            btn.Margin = new Thickness(3, 0, 0, 0);
            btn.Padding = new Thickness(7, 3, 7, 3);
            btn.Background = danger
                ? new SolidColorBrush(System.Windows.Media.Color.FromArgb(68, 185, 28, 28))
                : new SolidColorBrush(System.Windows.Media.Color.FromArgb(46, 255, 255, 255));
            btn.BorderBrush = new SolidColorBrush(System.Windows.Media.Color.FromArgb(50, 255, 255, 255));
            btn.BorderThickness = new Thickness(1);

            ControlTemplate tpl = new ControlTemplate(typeof(Button));
            FrameworkElementFactory bd = new FrameworkElementFactory(typeof(Border));
            bd.SetValue(Border.BackgroundProperty, new TemplateBindingExtension(Button.BackgroundProperty));
            bd.SetValue(Border.BorderBrushProperty, new TemplateBindingExtension(Button.BorderBrushProperty));
            bd.SetValue(Border.BorderThicknessProperty, new TemplateBindingExtension(Button.BorderThicknessProperty));
            bd.SetValue(Border.CornerRadiusProperty, new CornerRadius(7));
            bd.SetValue(Border.PaddingProperty, new TemplateBindingExtension(Button.PaddingProperty));
            FrameworkElementFactory cp = new FrameworkElementFactory(typeof(ContentPresenter));
            cp.SetValue(ContentPresenter.HorizontalAlignmentProperty, HorizontalAlignment.Center);
            cp.SetValue(ContentPresenter.VerticalAlignmentProperty, VerticalAlignment.Center);
            bd.AppendChild(cp);
            tpl.VisualTree = bd;
            btn.Template = tpl;
            btn.Click += onClick;
            return btn;
        }

        private void BuildUi()
        {
            _rootBorder = new Border();
            _rootBorder.CornerRadius = new CornerRadius(8);
            _rootBorder.Background = MakeBgBrush(_bgOpacity);
            _rootBorder.BorderBrush = new SolidColorBrush(System.Windows.Media.Color.FromArgb(64, 255, 255, 255));
            _rootBorder.BorderThickness = new Thickness(1);

            DockPanel rootDock = new DockPanel();
            rootDock.LastChildFill = true;

            // Header bar (Title on *, buttons on Right - never clipped!)
            _headerBorder = new Border();
            _headerBorder.Background = MakeHeaderBrush(_bgOpacity);
            _headerBorder.CornerRadius = new CornerRadius(8, 8, 0, 0);
            _headerBorder.Padding = new Thickness(11, 7, 9, 7);
            _headerBorder.Cursor = Cursors.SizeAll;
            _headerBorder.MouseLeftButtonDown += delegate(object s, MouseButtonEventArgs e)
            {
                if (e.ButtonState == MouseButtonState.Pressed)
                {
                    try { DragMove(); SavePrefs(); } catch { }
                }
            };

            Grid headerGrid = new Grid();
            ColumnDefinition colTitle = new ColumnDefinition();
            colTitle.Width = new GridLength(1, GridUnitType.Star);
            ColumnDefinition colBtns = new ColumnDefinition();
            colBtns.Width = GridLength.Auto;
            headerGrid.ColumnDefinitions.Add(colTitle);
            headerGrid.ColumnDefinitions.Add(colBtns);

            DockPanel titleDock = new DockPanel();
            _statusDot = new Ellipse();
            _statusDot.Width = 9;
            _statusDot.Height = 9;
            _statusDot.Fill = new SolidColorBrush(System.Windows.Media.Color.FromRgb(142, 160, 184));
            _statusDot.Margin = new Thickness(0, 0, 7, 0);
            _statusDot.VerticalAlignment = VerticalAlignment.Center;
            DockPanel.SetDock(_statusDot, Dock.Left);
            titleDock.Children.Add(_statusDot);

            _titleText = new TextBlock();
            _titleText.Text = "连接中…";
            _titleText.Foreground = System.Windows.Media.Brushes.White;
            _titleText.FontFamily = new System.Windows.Media.FontFamily("Microsoft YaHei UI, Segoe UI");
            _titleText.FontWeight = FontWeights.SemiBold;
            _titleText.FontSize = 12;
            _titleText.TextTrimming = TextTrimming.CharacterEllipsis;
            _titleText.VerticalAlignment = VerticalAlignment.Center;
            _titleText.Effect = MakeTextShadow();
            titleDock.Children.Add(_titleText);
            Grid.SetColumn(titleDock, 0);
            headerGrid.Children.Add(titleDock);

            StackPanel btnRow = new StackPanel();
            btnRow.Orientation = Orientation.Horizontal;
            btnRow.VerticalAlignment = VerticalAlignment.Center;
            _playPauseBtn = MakePillButton("▶/⏸", "启动 / 暂停", delegate { ToggleStartPause(); });
            _expandBtn = MakePillButton(_expanded ? "收起" : "展开", "展开 / 收起详报", delegate { ToggleExpand(); });
            Button webBtn = MakePillButton("网页", "打开 Web 观战台", delegate { OpenWeb(); });
            _passBtn = MakePillButton("穿透", "鼠标穿透开关 (Ctrl+Alt+H 恢复)", delegate { ToggleClickThrough(); });
            Button trayBtn = MakePillButton("托盘", "隐藏到系统托盘，不干扰桌面", delegate { HideToTray(); });
            Button closeBtn = MakePillButton("✕", "退出浮窗", delegate { Close(); }, true);
            btnRow.Children.Add(_playPauseBtn);
            btnRow.Children.Add(_expandBtn);
            btnRow.Children.Add(webBtn);
            btnRow.Children.Add(_passBtn);
            btnRow.Children.Add(trayBtn);
            btnRow.Children.Add(closeBtn);
            Grid.SetColumn(btnRow, 1);
            headerGrid.Children.Add(btnRow);

            _headerBorder.Child = headerGrid;
            DockPanel.SetDock(_headerBorder, Dock.Top);
            rootDock.Children.Add(_headerBorder);

            // Compact summary strip
            StackPanel compactBox = new StackPanel();
            compactBox.Margin = new Thickness(12, 6, 12, 6);
            _headlineText = new TextBlock();
            _headlineText.Text = "等待房间数据…";
            _headlineText.Foreground = new SolidColorBrush(System.Windows.Media.Color.FromRgb(245, 248, 255));
            _headlineText.FontFamily = new System.Windows.Media.FontFamily("Microsoft YaHei UI, Segoe UI");
            _headlineText.FontSize = 12;
            _headlineText.TextTrimming = TextTrimming.CharacterEllipsis;
            _headlineText.Effect = MakeTextShadow();
            compactBox.Children.Add(_headlineText);

            _subText = new TextBlock();
            _subText.Text = "总结模型: deepseek-v4.1-flash";
            _subText.Foreground = new SolidColorBrush(System.Windows.Media.Color.FromRgb(186, 230, 253));
            _subText.FontFamily = new System.Windows.Media.FontFamily("Microsoft YaHei UI, Segoe UI");
            _subText.FontSize = 10.5;
            _subText.Margin = new Thickness(0, 3, 0, 0);
            _subText.Effect = MakeTextShadow();
            compactBox.Children.Add(_subText);
            DockPanel.SetDock(compactBox, Dock.Top);
            rootDock.Children.Add(compactBox);

            // Expanded panel
            _expandedPanel = new StackPanel();
            _expandedPanel.Margin = new Thickness(12, 2, 12, 10);
            _expandedPanel.Visibility = _expanded ? Visibility.Visible : Visibility.Collapsed;

            Grid ctrlRow = new Grid();
            ctrlRow.Margin = new Thickness(0, 0, 0, 6);
            ColumnDefinition c1 = new ColumnDefinition(); c1.Width = new GridLength(1, GridUnitType.Star);
            ColumnDefinition c2 = new ColumnDefinition(); c2.Width = GridLength.Auto;
            ctrlRow.ColumnDefinitions.Add(c1);
            ctrlRow.ColumnDefinitions.Add(c2);

            _roomCombo = new ComboBox();
            _roomCombo.Height = 25;
            _roomCombo.FontSize = 11.5;
            _roomCombo.SelectionChanged += OnRoomChanged;
            Grid.SetColumn(_roomCombo, 0);
            ctrlRow.Children.Add(_roomCombo);

            StackPanel alphaBox = new StackPanel();
            alphaBox.Orientation = Orientation.Horizontal;
            alphaBox.VerticalAlignment = VerticalAlignment.Center;
            alphaBox.Margin = new Thickness(10, 0, 0, 0);
            _opacityLabel = new TextBlock();
            _opacityLabel.Text = string.Format("透明 {0}%", (int)Math.Round(_bgOpacity * 100));
            _opacityLabel.Foreground = new SolidColorBrush(System.Windows.Media.Color.FromRgb(203, 213, 225));
            _opacityLabel.FontSize = 11;
            _opacityLabel.VerticalAlignment = VerticalAlignment.Center;
            alphaBox.Children.Add(_opacityLabel);

            _opacitySlider = new Slider();
            _opacitySlider.Minimum = 0.05;
            _opacitySlider.Maximum = 0.85;
            _opacitySlider.Value = _bgOpacity;
            _opacitySlider.Width = 78;
            _opacitySlider.Margin = new Thickness(6, 0, 0, 0);
            _opacitySlider.VerticalAlignment = VerticalAlignment.Center;
            _opacitySlider.ValueChanged += delegate(object s, RoutedPropertyChangedEventArgs<double> e)
            {
                SetGlassOpacity(e.NewValue);
            };
            alphaBox.Children.Add(_opacitySlider);
            Grid.SetColumn(alphaBox, 1);
            ctrlRow.Children.Add(alphaBox);
            _expandedPanel.Children.Add(ctrlRow);

            Border scrollFrame = new Border();
            scrollFrame.CornerRadius = new CornerRadius(10);
            scrollFrame.Background = new SolidColorBrush(System.Windows.Media.Color.FromArgb(30, 8, 12, 20));
            scrollFrame.BorderBrush = new SolidColorBrush(System.Windows.Media.Color.FromArgb(45, 255, 255, 255));
            scrollFrame.BorderThickness = new Thickness(1);
            scrollFrame.Height = 290;
            scrollFrame.Padding = new Thickness(8);

            ScrollViewer sv = new ScrollViewer();
            sv.VerticalScrollBarVisibility = ScrollBarVisibility.Auto;
            _messagesPanel = new StackPanel();
            sv.Content = _messagesPanel;
            scrollFrame.Child = sv;
            _expandedPanel.Children.Add(scrollFrame);

            Grid inputGrid = new Grid();
            inputGrid.Margin = new Thickness(0, 7, 0, 0);
            ColumnDefinition ic1 = new ColumnDefinition(); ic1.Width = new GridLength(1, GridUnitType.Star);
            ColumnDefinition ic2 = new ColumnDefinition(); ic2.Width = GridLength.Auto;
            inputGrid.ColumnDefinitions.Add(ic1);
            inputGrid.ColumnDefinitions.Add(ic2);

            _interjectBox = new TextBox();
            _interjectBox.Height = 28;
            _interjectBox.Padding = new Thickness(8, 4, 8, 4);
            _interjectBox.FontSize = 12;
            _interjectBox.Foreground = System.Windows.Media.Brushes.White;
            _interjectBox.CaretBrush = System.Windows.Media.Brushes.White;
            _interjectBox.Background = new SolidColorBrush(System.Windows.Media.Color.FromArgb(95, 10, 15, 26));
            _interjectBox.BorderBrush = new SolidColorBrush(System.Windows.Media.Color.FromArgb(55, 255, 255, 255));
            _interjectBox.KeyDown += delegate(object s, KeyEventArgs e)
            {
                if (e.Key == Key.Enter) SendInterject();
            };
            Grid.SetColumn(_interjectBox, 0);
            inputGrid.Children.Add(_interjectBox);

            Button sendBtn = MakePillButton("插话发送", "发送人类插话给当前房间", delegate { SendInterject(); });
            sendBtn.Margin = new Thickness(6, 0, 0, 0);
            sendBtn.Padding = new Thickness(11, 5, 11, 5);
            Grid.SetColumn(sendBtn, 1);
            inputGrid.Children.Add(sendBtn);
            _expandedPanel.Children.Add(inputGrid);

            rootDock.Children.Add(_expandedPanel);
            _rootBorder.Child = rootDock;
            Content = _rootBorder;
        }

        private void InitTrayIcon()
        {
            Bitmap bmp = new Bitmap(16, 16);
            using (Graphics g = Graphics.FromImage(bmp))
            {
                g.SmoothingMode = System.Drawing.Drawing2D.SmoothingMode.AntiAlias;
                g.Clear(System.Drawing.Color.Transparent);
                using (System.Drawing.Brush bg = new System.Drawing.SolidBrush(System.Drawing.Color.FromArgb(240, 29, 78, 216)))
                {
                    g.FillEllipse(bg, 1, 1, 14, 14);
                }
                using (System.Drawing.Brush dot = new System.Drawing.SolidBrush(System.Drawing.Color.FromArgb(255, 125, 211, 252)))
                {
                    g.FillEllipse(dot, 5, 5, 6, 6);
                }
            }
            _trayIcon = new WinForms.NotifyIcon();
            _trayIcon.Icon = System.Drawing.Icon.FromHandle(bmp.GetHicon());
            _trayIcon.Text = "Agent Collab 观战浮窗";
            _trayIcon.Visible = true;
            _trayIcon.DoubleClick += delegate { Dispatcher.Invoke(RestoreFromTray); };
            _trayIcon.MouseClick += delegate(object s, WinForms.MouseEventArgs e)
            {
                if (e.Button == WinForms.MouseButtons.Left) Dispatcher.Invoke(RestoreFromTray);
            };

            WinForms.ContextMenuStrip menu = new WinForms.ContextMenuStrip();
            _trayToggleItem = new WinForms.ToolStripMenuItem("隐藏到托盘");
            _trayToggleItem.Click += delegate { Dispatcher.Invoke(ToggleTrayVisibility); };
            menu.Items.Add(_trayToggleItem);

            WinForms.ToolStripMenuItem webItem = new WinForms.ToolStripMenuItem("打开 Web 观战台");
            webItem.Click += delegate { OpenWeb(); };
            menu.Items.Add(webItem);

            WinForms.ToolStripMenuItem ppItem = new WinForms.ToolStripMenuItem("启动 / 暂停讨论");
            ppItem.Click += delegate { ToggleStartPause(); };
            menu.Items.Add(ppItem);

            _trayPassItem = new WinForms.ToolStripMenuItem("开启/关闭鼠标穿透 (Ctrl+Alt+H)");
            _trayPassItem.Click += delegate { Dispatcher.Invoke(ToggleClickThrough); };
            menu.Items.Add(_trayPassItem);

            WinForms.ToolStripMenuItem alphaMenu = new WinForms.ToolStripMenuItem("透明度预设");
            double[] presets = new double[] { 0.10, 0.18, 0.30, 0.50, 0.72 };
            foreach (double preset in presets)
            {
                double val = preset;
                WinForms.ToolStripMenuItem item = new WinForms.ToolStripMenuItem(string.Format("{0}% 底色", (int)Math.Round(val * 100)));
                item.Click += delegate { Dispatcher.Invoke(delegate { SetGlassOpacity(val); }); };
                alphaMenu.DropDownItems.Add(item);
            }
            menu.Items.Add(alphaMenu);

            menu.Items.Add(new WinForms.ToolStripSeparator());
            WinForms.ToolStripMenuItem exitItem = new WinForms.ToolStripMenuItem("退出浮窗");
            exitItem.Click += delegate { Dispatcher.Invoke(Close); };
            menu.Items.Add(exitItem);

            _trayIcon.ContextMenuStrip = menu;
        }

        private void HideToTray()
        {
            Hide();
            if (_trayToggleItem != null) _trayToggleItem.Text = "显示桌面浮窗";
        }

        private void RestoreFromTray()
        {
            Show();
            Activate();
            if (_trayToggleItem != null) _trayToggleItem.Text = "隐藏到托盘";
        }

        private void ToggleTrayVisibility()
        {
            if (IsVisible) HideToTray();
            else RestoreFromTray();
        }

        private void SetGlassOpacity(double value)
        {
            _bgOpacity = Math.Max(0.05, Math.Min(0.85, value));
            _rootBorder.Background = MakeBgBrush(_bgOpacity);
            _headerBorder.Background = MakeHeaderBrush(_bgOpacity);
            if (_opacityLabel != null)
            {
                _opacityLabel.Text = string.Format("透明 {0}%", (int)Math.Round(_bgOpacity * 100));
            }
            if (_opacitySlider != null && Math.Abs(_opacitySlider.Value - _bgOpacity) > 0.005)
            {
                _opacitySlider.Value = _bgOpacity;
            }
            ApplyAcrylicTint(_bgOpacity);
            SavePrefs();
        }

        private void OnSourceInitializedHandler(object sender, EventArgs e)
        {
            _hwnd = new WindowInteropHelper(this).Handle;
            HwndSource src = HwndSource.FromHwnd(_hwnd);
            if (src != null)
            {
                if (src.CompositionTarget != null)
                {
                    src.CompositionTarget.BackgroundColor = Colors.Transparent;
                }
                src.AddHook(WndProc);
            }

            // Windows 11 Rounded Corners + Win32 controllable-alpha Acrylic BlurBehind
            int dark = 1;
            int hr1 = Native.DwmSetWindowAttribute(_hwnd, Native.DWMWA_USE_IMMERSIVE_DARK_MODE, ref dark, 4);
            int roundPref = Native.DWMWCP_ROUND;
            int hr2 = Native.DwmSetWindowAttribute(_hwnd, Native.DWMWA_WINDOW_CORNER_PREFERENCE, ref roundPref, 4);
            int borderCol = unchecked((int)0xFFFFFFFE);
            int hr4 = Native.DwmSetWindowAttribute(_hwnd, Native.DWMWA_BORDER_COLOR, ref borderCol, 4);
            int acrylicOk = ApplyAcrylicTint(_bgOpacity);
            if (_smokeMode)
            {
                string logDir = System.IO.Path.Combine(Program.DataRoot, "logs");
                Directory.CreateDirectory(logDir);
                File.WriteAllText(
                    System.IO.Path.Combine(logDir, "hud-wpf-smoke.txt"),
                    string.Format("dark={0} round={1} border={2} wca_acrylic={3} opacity={4}", hr1, hr2, hr4, acrylicOk, _bgOpacity),
                    Encoding.UTF8);
            }

            // Hide from Alt+Tab like a desktop widget
            int ex = Native.GetWindowLong(_hwnd, Native.GWL_EXSTYLE);
            Native.SetWindowLong(_hwnd, Native.GWL_EXSTYLE, ex | Native.WS_EX_TOOLWINDOW);

            Native.RegisterHotKey(_hwnd, 1, Native.MOD_CONTROL | Native.MOD_ALT, Native.VK_H);
        }

        private IntPtr WndProc(IntPtr hwnd, int msg, IntPtr wParam, IntPtr lParam, ref bool handled)
        {
            if (msg == Native.WM_HOTKEY && wParam.ToInt32() == 1)
            {
                ToggleClickThrough();
                handled = true;
            }
            return IntPtr.Zero;
        }

        private void ToggleClickThrough()
        {
            _clickThrough = !_clickThrough;
            if (_hwnd != IntPtr.Zero)
            {
                int ex = Native.GetWindowLong(_hwnd, Native.GWL_EXSTYLE);
                if (_clickThrough) ex = ex | Native.WS_EX_LAYERED | Native.WS_EX_TRANSPARENT;
                else ex = ex & ~Native.WS_EX_TRANSPARENT;
                Native.SetWindowLong(_hwnd, Native.GWL_EXSTYLE, ex);
            }
            _passBtn.Content = _clickThrough ? "穿透中" : "穿透";
            if (_clickThrough) _subText.Text = "已开启鼠标穿透 · 按 Ctrl+Alt+H 或托盘菜单恢复";
            else RenderState();
        }

        private void ToggleExpand()
        {
            _expanded = !_expanded;
            _expandBtn.Content = _expanded ? "收起" : "展开";
            _expandedPanel.Visibility = _expanded ? Visibility.Visible : Visibility.Collapsed;
            Width = _expanded ? 492 : 472;
            Height = _expanded ? 465 : 92;
            SavePrefs();
        }

        private void OpenWeb()
        {
            try { Process.Start(new ProcessStartInfo(_baseUrl) { UseShellExecute = true }); } catch { }
        }

        private void OnLoadedHandler(object sender, RoutedEventArgs e)
        {
            if (_smokeMode)
            {
                Close();
                return;
            }
            Task.Run(async delegate { await SyncLoopAsync(_cts.Token); });
            Task.Run(async delegate { await WebSocketLoopAsync(_cts.Token); });
        }

        private void OnClosingHandler(object sender, System.ComponentModel.CancelEventArgs e)
        {
            SavePrefs();
            _cts.Cancel();
            if (_hwnd != IntPtr.Zero) Native.UnregisterHotKey(_hwnd, 1);
            if (_trayIcon != null)
            {
                _trayIcon.Visible = false;
                _trayIcon.Dispose();
            }
        }

        private async Task SyncLoopAsync(CancellationToken token)
        {
            while (!token.IsCancellationRequested)
            {
                await RefreshOnceAsync();
                try { await Task.Delay(2500, token); } catch { break; }
            }
        }

        private async Task WebSocketLoopAsync(CancellationToken token)
        {
            string wsUrl = _baseUrl.Replace("http://", "ws://").Replace("https://", "wss://") + "/ws";
            while (!token.IsCancellationRequested)
            {
                bool failed = false;
                try
                {
                    using (ClientWebSocket ws = new ClientWebSocket())
                    {
                        await ws.ConnectAsync(new Uri(wsUrl), token);
                        await RefreshOnceAsync();
                        byte[] buf = new byte[4096];
                        while (ws.State == WebSocketState.Open && !token.IsCancellationRequested)
                        {
                            WebSocketReceiveResult res = await ws.ReceiveAsync(new ArraySegment<byte>(buf), token);
                            if (res.MessageType == WebSocketMessageType.Close) break;
                            await RefreshOnceAsync();
                        }
                    }
                }
                catch
                {
                    failed = true;
                }
                if (failed)
                {
                    try { await Task.Delay(2000, token); } catch { break; }
                }
            }
        }

        private async Task RefreshOnceAsync()
        {
            try
            {
                string roomsRaw = await _http.GetStringAsync(_baseUrl + "/api/rooms");
                Dictionary<string, object> roomsObj = _json.Deserialize<Dictionary<string, object>>(roomsRaw);
                object[] arr = roomsObj != null && roomsObj.ContainsKey("rooms") ? roomsObj["rooms"] as object[] : null;
                List<Dictionary<string, object>> list = new List<Dictionary<string, object>>();
                if (arr != null)
                {
                    foreach (object item in arr)
                    {
                        Dictionary<string, object> d = item as Dictionary<string, object>;
                        if (d != null) list.Add(d);
                    }
                }
                string target = _currentRoomId;
                if (string.IsNullOrEmpty(target) && list.Count > 0) target = list[0]["room_id"].ToString();
                Dictionary<string, object> detail = null;
                if (!string.IsNullOrEmpty(target))
                {
                    try
                    {
                        string detailRaw = await _http.GetStringAsync(_baseUrl + "/api/rooms/" + Uri.EscapeDataString(target));
                        detail = _json.Deserialize<Dictionary<string, object>>(detailRaw);
                    }
                    catch { detail = null; }
                }
                Dispatcher.Invoke(delegate
                {
                    _roomsCache = list;
                    if (!string.IsNullOrEmpty(target)) _currentRoomId = target;
                    _detailCache = detail;
                    RenderState();
                });
            }
            catch
            {
                Dispatcher.Invoke(delegate
                {
                    _statusDot.Fill = new SolidColorBrush(System.Windows.Media.Color.FromRgb(248, 81, 73));
                    _titleText.Text = "Hub 未连接 (" + _baseUrl + ")";
                });
            }
        }

        private System.Windows.Media.Color StateColor(string state)
        {
            if (state == "running") return System.Windows.Media.Color.FromRgb(63, 185, 80);
            if (state == "ready_to_merge") return System.Windows.Media.Color.FromRgb(56, 189, 248);
            if (state == "waiting_human" || state == "paused") return System.Windows.Media.Color.FromRgb(240, 180, 41);
            if (state == "converged") return System.Windows.Media.Color.FromRgb(88, 166, 255);
            if (state == "error" || state == "stagnated" || state == "budget_exhausted") return System.Windows.Media.Color.FromRgb(248, 81, 73);
            return System.Windows.Media.Color.FromRgb(142, 160, 184);
        }

        private void RenderState()
        {
            _suppressRoomSelection = true;
            _roomCombo.Items.Clear();
            int selIdx = -1;
            for (int i = 0; i < _roomsCache.Count; i++)
            {
                Dictionary<string, object> r = _roomsCache[i];
                string rid = r["room_id"].ToString();
                _roomCombo.Items.Add(r["title"].ToString() + " (" + rid + ")");
                if (rid == _currentRoomId) selIdx = i;
            }
            if (selIdx >= 0) _roomCombo.SelectedIndex = selIdx;
            _suppressRoomSelection = false;

            if (_detailCache == null || !_detailCache.ContainsKey("room"))
            {
                _statusDot.Fill = new SolidColorBrush(StateColor("idle"));
                _titleText.Text = "尚无群聊房间 · 点“网页”新建";
                _headlineText.Text = "在 Web 观战台创建房间后，这里会实时同步战况。";
                if (_trayIcon != null) _trayIcon.Text = "Agent Collab - 等待房间";
                return;
            }

            Dictionary<string, object> room = (Dictionary<string, object>)_detailCache["room"];
            Dictionary<string, object> summary = _detailCache.ContainsKey("summary") ? _detailCache["summary"] as Dictionary<string, object> : null;
            object[] messages = _detailCache.ContainsKey("messages") ? _detailCache["messages"] as object[] : null;
            int unsummarized = _detailCache.ContainsKey("unsummarized_count") ? Convert.ToInt32(_detailCache["unsummarized_count"]) : 0;

            string state = room["state"].ToString();
            _currentState = state;
            string title = room["title"].ToString();
            string turns = room["turns_used"] + "/" + room["max_turns"];
            string active = room.ContainsKey("active_speaker") && room["active_speaker"] != null ? room["active_speaker"].ToString() : null;
            string speakerSuffix = !string.IsNullOrEmpty(active) ? (" · " + active + " 发言中") : "";

            _statusDot.Fill = new SolidColorBrush(StateColor(state));
            _titleText.Text = string.Format("{0} [{1}]{2}", title, turns, speakerSuffix);

            string badge = summary != null && summary.ContainsKey("status_badge") ? summary["status_badge"].ToString() : state;
            string headline = summary != null && summary.ContainsKey("headline") ? summary["headline"].ToString() : "等待讨论";
            _headlineText.Text = string.Format("[{0}] {1}", badge, headline);
            if (!_clickThrough)
            {
                string phase = room.ContainsKey("phase") && room["phase"] != null ? room["phase"].ToString() : "discuss";
                string phaseLabel = phase == "execute" ? "施工" : (phase == "review_ready" ? "待验收" : "讨论");
                _subText.Text = string.Format("阶段:{0} · 模式:{1} · 状态:{2} · 待归纳:{3}", phaseLabel, room["mode"], state, unsummarized);
            }
            if (_trayIcon != null)
            {
                string trayTxt = string.Format("Agent Collab [{0}] {1}", turns, state);
                _trayIcon.Text = trayTxt.Length > 63 ? trayTxt.Substring(0, 63) : trayTxt;
            }

            _messagesPanel.Children.Clear();
            string md = summary != null && summary.ContainsKey("markdown") && summary["markdown"] != null ? summary["markdown"].ToString() : "暂无总结";
            AddPanelSection("实时简报 (deepseek-v4.1-flash)", md, System.Windows.Media.Color.FromRgb(125, 211, 252));

            if (messages != null && messages.Length > 0)
            {
                int start = Math.Max(0, messages.Length - 5);
                for (int i = start; i < messages.Length; i++)
                {
                    Dictionary<string, object> m = messages[i] as Dictionary<string, object>;
                    if (m == null) continue;
                    string sender = m["sender"].ToString();
                    string intent = m["intent"].ToString();
                    string body = m["body"].ToString().Replace("\r", "").Replace("\n", " ");
                    if (body.Length > 150) body = body.Substring(0, 150) + "…";
                    System.Windows.Media.Color col = sender == "BlueLake"
                        ? System.Windows.Media.Color.FromRgb(88, 166, 255)
                        : (sender == "GreenCastle"
                            ? System.Windows.Media.Color.FromRgb(63, 185, 80)
                            : System.Windows.Media.Color.FromRgb(240, 180, 41));
                    AddPanelSection(string.Format("#{0} {1} · {2}", m["seq"], sender, intent), body, col);
                }
            }
        }

        private void AddPanelSection(string header, string body, System.Windows.Media.Color accent)
        {
            Border card = new Border();
            card.CornerRadius = new CornerRadius(7);
            card.Background = new SolidColorBrush(System.Windows.Media.Color.FromArgb(26, 255, 255, 255));
            card.BorderBrush = new SolidColorBrush(System.Windows.Media.Color.FromArgb(165, accent.R, accent.G, accent.B));
            card.BorderThickness = new Thickness(2.5, 0, 0, 0);
            card.Padding = new Thickness(8, 5, 8, 5);
            card.Margin = new Thickness(0, 0, 0, 6);

            StackPanel sp = new StackPanel();
            TextBlock h = new TextBlock();
            h.Text = header;
            h.Foreground = new SolidColorBrush(accent);
            h.FontWeight = FontWeights.SemiBold;
            h.FontSize = 11;
            h.Effect = MakeTextShadow();
            sp.Children.Add(h);

            TextBlock b = new TextBlock();
            b.Text = body;
            b.Foreground = new SolidColorBrush(System.Windows.Media.Color.FromRgb(241, 245, 249));
            b.FontSize = 11.5;
            b.TextWrapping = TextWrapping.Wrap;
            b.Margin = new Thickness(0, 2, 0, 0);
            b.Effect = MakeTextShadow();
            sp.Children.Add(b);
            card.Child = sp;
            _messagesPanel.Children.Add(card);
        }

        private void OnRoomChanged(object sender, SelectionChangedEventArgs e)
        {
            if (_suppressRoomSelection) return;
            int idx = _roomCombo.SelectedIndex;
            if (idx >= 0 && idx < _roomsCache.Count)
            {
                _currentRoomId = _roomsCache[idx]["room_id"].ToString();
                SavePrefs();
                Task.Run(async delegate { await RefreshOnceAsync(); });
            }
        }

        private void ToggleStartPause()
        {
            if (string.IsNullOrEmpty(_currentRoomId)) return;
            string action = _currentState == "running" ? "pause" : "start";
            string rid = _currentRoomId;
            Task.Run(async delegate
            {
                try
                {
                    await _http.PostAsync(_baseUrl + "/api/rooms/" + Uri.EscapeDataString(rid) + "/" + action, new StringContent("{}", Encoding.UTF8, "application/json"));
                    await RefreshOnceAsync();
                }
                catch { }
            });
        }

        private void SendInterject()
        {
            if (string.IsNullOrEmpty(_currentRoomId)) return;
            string txt = _interjectBox.Text.Trim();
            if (string.IsNullOrEmpty(txt)) return;
            _interjectBox.Text = "";
            string rid = _currentRoomId;
            string payload = _json.Serialize(new Dictionary<string, object> { { "text", txt }, { "target", "auto" } });
            Task.Run(async delegate
            {
                try
                {
                    await _http.PostAsync(_baseUrl + "/api/rooms/" + Uri.EscapeDataString(rid) + "/interject", new StringContent(payload, Encoding.UTF8, "application/json"));
                    await RefreshOnceAsync();
                }
                catch { }
            });
        }
    }

    internal static class Program
    {
        internal static string DataRoot
        {
            get
            {
                return Environment.GetEnvironmentVariable("AGENT_COLLAB_ROOT")
                    ?? System.IO.Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile), ".agent-collab");
            }
        }

        [STAThread]
        public static int Main(string[] args)
        {
            string url = "http://127.0.0.1:8780";
            string prefs = System.IO.Path.Combine(DataRoot, "rooms", "_hud_prefs.json");
            bool smoke = false;
            for (int i = 0; i < args.Length; i++)
            {
                if (args[i] == "--url" && i + 1 < args.Length) url = args[++i];
                else if (args[i] == "--prefs" && i + 1 < args.Length) prefs = args[++i];
                else if (args[i] == "--smoke") smoke = true;
            }

            bool createdNew;
            using (Mutex mutex = new Mutex(true, @"Local\AgentCollabHUD", out createdNew))
            {
                if (!smoke && !createdNew)
                {
                    return 0;
                }
                Application app = new Application();
                HudWindow win = new HudWindow(url, prefs, smoke);
                app.Run(win);
                return 0;
            }
        }
    }
}

using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.Json;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Interop;
using System.Windows.Media;
using System.Windows.Threading;
using AlfaJarvis.Core;

namespace AlfaJarvis.App;

public partial class MainWindow : Window
{
    private const int HotkeyIdPrimary = 9001;
    private const int HotkeyIdSecondaryPause = 9002;
    private const int HotkeyIdBackupAltJ = 9003;
    private const string HotkeyConfigPath = @"/workspace/project";
    private const double CompactWidth = 480;
    private const double CompactHeight = 112;
    private const double ExpandedWidth = 590;
    private const double ExpandedHeight = 700;

    [DllImport("user32.dll", SetLastError = true)]
    private static extern bool DestroyIcon(IntPtr hIcon);

    private readonly WinMmRecorder _recorder = new();
    private readonly WinMmPlayer _player = new();
    private readonly JarvisRealtimeClient _client = new();
    private readonly DispatcherTimer _animTimer;
    private readonly DispatcherTimer _briefPollTimer;

    private System.Windows.Forms.NotifyIcon? _trayIcon;
    private IntPtr _trayIconHandle = IntPtr.Zero;
    private HwndSource? _hwndSource;
    private HotkeySpec _primaryHotkey = new(0, Win32SystemProbe.VK_SCROLL, "SCROLL LOCK");
    private bool _capturingNewHotkey;
    private bool _isExpanded;
    private bool _dockedOnDisplay4;
    private bool _cleanedUp;
    private bool _isStartingVoice;
    private bool _openedByProactiveAlert;
    private DateTime _lastVoiceActivityUtc = DateTime.UtcNow;
    private DateTime _lastProactiveWakeUtc = DateTime.MinValue;
    private double _latestMicRms;
    private double _smoothedEnergy;
    private double _breathPhase;

    public MainWindow()
    {
        InitializeComponent();

        _recorder.OnFrameCaptured += HandleMicFrameCaptured;
        _client.OnStatusChanged += status => Dispatcher.BeginInvoke(() => CapsuleSubtitleText.Text = status);
        _client.OnAssistantReply += reply => Dispatcher.BeginInvoke(() =>
        {
            _lastVoiceActivityUtc = DateTime.UtcNow;
            if (!string.IsNullOrWhiteSpace(reply))
            {
                FullAssistantReplyText.Text = reply;
                CapsuleSubtitleText.Text = reply;
            }
        });
        _client.OnUserTranscript += transcript => Dispatcher.BeginInvoke(() =>
        {
            _lastVoiceActivityUtc = DateTime.UtcNow;
            _openedByProactiveAlert = false; // Владелец вступил в живой диалог — держим стандартный таймаут 45 с
            if (!string.IsNullOrWhiteSpace(transcript))
            {
                LastUserTranscriptText.Text = $"Ты сказал: «{transcript}»";
                LastUserTranscriptText.Visibility = Visibility.Visible;
            }
        });
        _client.OnTtsAudioChunk += (pcmBytes, rate) =>
        {
            _lastVoiceActivityUtc = DateTime.UtcNow;
            _player.EnqueuePcm(pcmBytes, rate);
        };
        _client.OnBargeInStop += () => _player.FlushImmediately();
        _client.OnBriefUpdated += (sessions, mails) => Dispatcher.BeginInvoke(() => RenderBriefCards(sessions, mails));
        _client.OnProactiveAlert += (cardId, headline) => Dispatcher.BeginInvoke(() => HandleProactiveAlertAsync(cardId, headline));

        _animTimer = new DispatcherTimer(DispatcherPriority.Render)
        {
            Interval = TimeSpan.FromMilliseconds(16)
        };
        _animTimer.Tick += AnimTimer_Tick;

        _briefPollTimer = new DispatcherTimer
        {
            Interval = TimeSpan.FromSeconds(25)
        };
        _briefPollTimer.Tick += async (_, _) => await _client.RefreshBriefAsync();

        Loaded += MainWindow_Loaded;
        Closing += MainWindow_Closing;
    }

    private async void MainWindow_Loaded(object sender, RoutedEventArgs e)
    {
        LoadSavedHotkeyOrDefault();
        PositionOnMonitor(toDisplay4: false);
        InitializeSystemTray();
        RegisterGlobalHotkeys();

        _animTimer.Start();
        _briefPollTimer.Start();

        _client.StartBackgroundBridge();
        await _client.RefreshBriefAsync();
        SyncDrivingModeButton();
    }

    private void LoadSavedHotkeyOrDefault()
    {
        try
        {
            if (File.Exists(HotkeyConfigPath))
            {
                string raw = File.ReadAllText(HotkeyConfigPath, Encoding.UTF8);
                var saved = JsonSerializer.Deserialize<HotkeySpec>(raw);
                if (saved is not null && JarvisCoreLogic.ValidateCustomHotkey(saved.Modifiers, saved.VirtualKey).Ok)
                {
                    _primaryHotkey = saved;
                }
            }
        }
        catch { }
        SyncHotkeyLabels();
    }

    private void SavePrimaryHotkey()
    {
        try
        {
            Directory.CreateDirectory(Path.GetDirectoryName(HotkeyConfigPath)!);
            File.WriteAllText(HotkeyConfigPath, JsonSerializer.Serialize(_primaryHotkey), Encoding.UTF8);
        }
        catch { }
    }

    private void SyncHotkeyLabels()
    {
        if (!_client.IsVoiceConnected)
        {
            ModeBadgeText.Text = _primaryHotkey.DisplayLabel.ToUpperInvariant();
        }
        RebindHotkeyBtn.Content = $"Клавиша: {_primaryHotkey.DisplayLabel}";
        if (_trayIcon is not null)
        {
            _trayIcon.Text = $"Альфа · Джарвис ({_primaryHotkey.DisplayLabel} — живой эфир)";
        }
    }

    private void RegisterGlobalHotkeys()
    {
        IntPtr hwnd = new WindowInteropHelper(this).Handle;
        if (_hwndSource is null)
        {
            _hwndSource = HwndSource.FromHwnd(hwnd);
            _hwndSource?.AddHook(WndProc);
        }

        Win32SystemProbe.UnregisterHotKey(hwnd, HotkeyIdPrimary);
        Win32SystemProbe.UnregisterHotKey(hwnd, HotkeyIdSecondaryPause);
        Win32SystemProbe.UnregisterHotKey(hwnd, HotkeyIdBackupAltJ);

        // 1. Основная одиночная клавиша (по умолчанию Scroll Lock, без Alt/Ctrl!)
        Win32SystemProbe.RegisterHotKey(
            hwnd,
            HotkeyIdPrimary,
            _primaryHotkey.Modifiers | Win32SystemProbe.MOD_NOREPEAT,
            _primaryHotkey.VirtualKey
        );

        // 2. Вторая удобная одиночная клавиша по соседству — Pause / Break (если она не занята как основная)
        if (_primaryHotkey.VirtualKey != Win32SystemProbe.VK_PAUSE || _primaryHotkey.Modifiers != 0)
        {
            Win32SystemProbe.RegisterHotKey(hwnd, HotkeyIdSecondaryPause, Win32SystemProbe.MOD_NOREPEAT, Win32SystemProbe.VK_PAUSE);
        }

        // 3. Резервное сочетание Alt+J на случай компактной клавиатуры без Scroll Lock / Pause
        Win32SystemProbe.RegisterHotKey(hwnd, HotkeyIdBackupAltJ, Win32SystemProbe.MOD_ALT | Win32SystemProbe.MOD_NOREPEAT, Win32SystemProbe.VK_J);
    }

    private IntPtr WndProc(IntPtr hwnd, int msg, IntPtr wParam, IntPtr lParam, ref bool handled)
    {
        if (msg == Win32SystemProbe.WM_HOTKEY)
        {
            int hkId = wParam.ToInt32();
            if (hkId is HotkeyIdPrimary or HotkeyIdSecondaryPause or HotkeyIdBackupAltJ)
            {
                handled = true;
                if (_capturingNewHotkey) return IntPtr.Zero;
                if (!IsVisible)
                {
                    ShowWithoutStealingFocus();
                }
                _ = ToggleVoiceSessionAsync();
            }
        }
        return IntPtr.Zero;
    }

    private void InitializeSystemTray()
    {
        using var bmp = new System.Drawing.Bitmap(32, 32);
        using (var g = System.Drawing.Graphics.FromImage(bmp))
        {
            g.SmoothingMode = System.Drawing.Drawing2D.SmoothingMode.AntiAlias;
            g.Clear(System.Drawing.Color.Transparent);
            using var outerBrush = new System.Drawing.SolidBrush(System.Drawing.Color.FromArgb(220, 8, 47, 73));
            using var midBrush = new System.Drawing.SolidBrush(System.Drawing.Color.FromArgb(255, 2, 132, 199));
            using var coreBrush = new System.Drawing.SolidBrush(System.Drawing.Color.FromArgb(255, 186, 230, 253));
            using var goldPen = new System.Drawing.Pen(System.Drawing.Color.FromArgb(220, 212, 185, 130), 1.6f);
            g.FillEllipse(outerBrush, 2, 2, 28, 28);
            g.DrawEllipse(goldPen, 2, 2, 28, 28);
            g.FillEllipse(midBrush, 6, 6, 20, 20);
            g.FillEllipse(coreBrush, 10, 9, 9, 9);
        }

        _trayIconHandle = bmp.GetHicon();
        var menu = new System.Windows.Forms.ContextMenuStrip();
        menu.Items.Add("Открыть командный пульт", null, (_, _) => Dispatcher.Invoke(() =>
        {
            RestoreAndFocus();
            if (!_isExpanded) SetExpandedMode(true);
        }));
        menu.Items.Add("Компактная сфера", null, (_, _) => Dispatcher.Invoke(() =>
        {
            RestoreAndFocus();
            if (_isExpanded) SetExpandedMode(false);
        }));
        menu.Items.Add("Живой эфир: Старт / Стоп (Scroll Lock / Pause)", null, (_, _) => Dispatcher.Invoke(() => _ = ToggleVoiceSessionAsync()));
        menu.Items.Add("Перенести D4 ↔ Основной экран", null, (_, _) => Dispatcher.Invoke(ToggleMonitorDock));
        menu.Items.Add(new System.Windows.Forms.ToolStripSeparator());
        menu.Items.Add("Закрыть Альфа · Джарвис", null, (_, _) => Dispatcher.Invoke(() =>
        {
            CleanupAllResources();
            Application.Current.Shutdown();
        }));

        _trayIcon = new System.Windows.Forms.NotifyIcon
        {
            Icon = System.Drawing.Icon.FromHandle(_trayIconHandle),
            Text = $"Альфа · Джарвис ({_primaryHotkey.DisplayLabel} — живой эфир)",
            ContextMenuStrip = menu,
            Visible = true
        };
        _trayIcon.DoubleClick += (_, _) => Dispatcher.Invoke(RestoreAndFocus);
    }

    private void HandleMicFrameCaptured(byte[] pcmBytes, double rms)
    {
        _latestMicRms = rms;
        if (rms > 0.035)
        {
            _lastVoiceActivityUtc = DateTime.UtcNow;
        }
        if (_client.IsVoiceConnected)
        {
            _ = _client.SendPcm16FrameAsync(pcmBytes);
        }
    }

    private async void HandleProactiveAlertAsync(string cardId, string headline)
    {
        if (!string.IsNullOrWhiteSpace(headline))
        {
            CapsuleSubtitleText.Text = headline;
            FullAssistantReplyText.Text = headline;
        }
        await _client.RefreshBriefAsync();

        if (_client.IsVoiceConnected || _isStartingVoice) return;
        if ((DateTime.UtcNow - _lastProactiveWakeUtc).TotalSeconds < 20) return;

        if (Win32SystemProbe.IsOtherAppUsingMicrophone())
        {
            _trayIcon?.ShowBalloonTip(5000, "Альфа · Джарвис", headline, System.Windows.Forms.ToolTipIcon.Info);
            ShowWithoutStealingFocus();
            return;
        }

        _lastProactiveWakeUtc = DateTime.UtcNow;
        ShowWithoutStealingFocus();
        await StartVoiceSessionInternalAsync(cardId, isProactive: true);
    }

    private async Task ToggleVoiceSessionAsync()
    {
        if (_client.IsVoiceConnected || _isStartingVoice)
        {
            await CloseVoiceToStandbyAsync();
        }
        else
        {
            await StartVoiceSessionInternalAsync("", isProactive: false);
        }
    }

    private async Task CloseVoiceToStandbyAsync()
    {
        _isStartingVoice = false;
        _openedByProactiveAlert = false;
        _recorder.Stop();
        _player.FlushImmediately();
        await _client.StopVoiceSessionAsync();
        UpdateVoiceVisualState(active: false);
    }

    private async Task StartVoiceSessionInternalAsync(string focusCardId, bool isProactive = false)
    {
        if (_isStartingVoice) return;
        _isStartingVoice = true;
        _openedByProactiveAlert = isProactive;
        _lastVoiceActivityUtc = DateTime.UtcNow;
        try
        {
            UpdateVoiceVisualState(active: true);
            await _client.StartVoiceSessionAsync(focusCardId);
            bool micOk = _recorder.Start(16000);
            if (!micOk)
            {
                CapsuleSubtitleText.Text = "Эфир подключён (микрофон недоступен — используй строку ввода)";
            }
        }
        catch (Exception ex)
        {
            _recorder.Stop();
            UpdateVoiceVisualState(active: false);
            CapsuleSubtitleText.Text = $"Не удалось открыть голосовой канал: {ex.Message}";
        }
        finally
        {
            _isStartingVoice = false;
        }
    }

    private void UpdateVoiceVisualState(bool active)
    {
        VoiceToggleBtn.Content = active ? "Стоп" : "Эфир";
        ModeBadgeText.Text = active ? "ЖИВОЙ ЭФИР" : _primaryHotkey.DisplayLabel.ToUpperInvariant();
        LiveDot.Fill = active
            ? new SolidColorBrush(Color.FromRgb(16, 185, 129))
            : new SolidColorBrush(Color.FromRgb(56, 189, 248));
    }

    private void AnimTimer_Tick(object? sender, EventArgs e)
    {
        _breathPhase += 0.055;
        bool speaking = _player.IsPlaying || _player.CurrentEnergy > 0.08;
        bool listening = _client.IsVoiceConnected;

        if (speaking)
        {
            _lastVoiceActivityUtc = DateTime.UtcNow;
        }
        else if (listening && !_isStartingVoice)
        {
            // Авто-сон микрофона: 12 с после проактивного доклада без ответа и 45 с после ручного вызова в тишине
            double maxIdleSec = _openedByProactiveAlert ? 12.0 : 45.0;
            if ((DateTime.UtcNow - _lastVoiceActivityUtc).TotalSeconds > maxIdleSec)
            {
                _ = CloseVoiceToStandbyAsync();
            }
        }

        double targetEnergy = speaking
            ? _player.CurrentEnergy
            : listening
                ? Math.Min(1.0, _latestMicRms * 7.5 + 0.08)
                : (Math.Sin(_breathPhase) * 0.5 + 0.5) * 0.12;

        _smoothedEnergy = _smoothedEnergy * 0.76 + targetEnergy * 0.24;

        OrbCoreScale.ScaleX = 1.0 + _smoothedEnergy * 0.22;
        OrbCoreScale.ScaleY = 1.0 + _smoothedEnergy * 0.22;
        OrbRingScale.ScaleX = 1.0 + _smoothedEnergy * 0.30;
        OrbRingScale.ScaleY = 1.0 + _smoothedEnergy * 0.30;
        OrbHaloScale.ScaleX = 1.0 + _smoothedEnergy * 0.42;
        OrbHaloScale.ScaleY = 1.0 + _smoothedEnergy * 0.42;

        if (speaking)
        {
            OrbStopInner.Color = Color.FromRgb(254, 243, 199);
            OrbStopMid.Color = Color.FromRgb(212, 185, 130);
            OrbStopOuter.Color = Color.FromRgb(120, 53, 15);
            OrbRing.Stroke = new SolidColorBrush(Color.FromArgb(190, 212, 185, 130));
        }
        else if (listening)
        {
            OrbStopInner.Color = Color.FromRgb(167, 243, 208);
            OrbStopMid.Color = Color.FromRgb(16, 185, 129);
            OrbStopOuter.Color = Color.FromRgb(6, 78, 59);
            OrbRing.Stroke = new SolidColorBrush(Color.FromArgb(185, 16, 185, 129));
        }
        else
        {
            OrbStopInner.Color = Color.FromRgb(186, 230, 253);
            OrbStopMid.Color = Color.FromRgb(2, 132, 199);
            OrbStopOuter.Color = Color.FromRgb(8, 47, 73);
            OrbRing.Stroke = new SolidColorBrush(Color.FromArgb(140, 56, 189, 248));
        }
    }

    private void RenderBriefCards(List<BriefSessionItem> sessions, List<BriefMailItem> mails)
    {
        SyncDrivingModeButton();
        SessionsCountText.Text = sessions.Count.ToString();
        MailsCountText.Text = mails.Count.ToString();

        SessionsCardsHost.Children.Clear();
        if (sessions.Count == 0)
        {
            SessionsCardsHost.Children.Add(BuildEmptyHint("Все сессии ИИ спокойны — открытых вопросов нет."));
        }
        else
        {
            foreach (var item in sessions)
            {
                SessionsCardsHost.Children.Add(BuildSessionCard(item));
            }
        }

        MailsCardsHost.Children.Clear();
        if (mails.Count == 0)
        {
            MailsCardsHost.Children.Add(BuildEmptyHint("Непрочитанных приоритетных писем нет."));
        }
        else
        {
            foreach (var mail in mails)
            {
                MailsCardsHost.Children.Add(BuildMailCard(mail));
            }
        }
    }

    private UIElement BuildEmptyHint(string text)
    {
        return new Border
        {
            Background = new SolidColorBrush(Color.FromArgb(120, 15, 23, 42)),
            BorderBrush = new SolidColorBrush(Color.FromArgb(35, 148, 163, 184)),
            BorderThickness = new Thickness(1),
            CornerRadius = new CornerRadius(12),
            Padding = new Thickness(12, 9, 12, 9),
            Margin = new Thickness(0, 0, 0, 6),
            Child = new TextBlock
            {
                Text = text,
                Foreground = new SolidColorBrush(Color.FromRgb(148, 163, 184)),
                FontSize = 13
            }
        };
    }

    private UIElement BuildSessionCard(BriefSessionItem item)
    {
        var stack = new StackPanel();
        var topRow = new DockPanel { LastChildFill = false };
        topRow.Children.Add(new TextBlock
        {
            Text = $"{(string.IsNullOrWhiteSpace(item.Project) ? "Портфель" : item.Project)} · {item.Provider.ToUpperInvariant()}",
            Foreground = new SolidColorBrush(Color.FromRgb(56, 189, 248)),
            FontSize = 13,
            FontWeight = FontWeights.SemiBold,
            VerticalAlignment = VerticalAlignment.Center
        });

        var talkBtn = new Button
        {
            Style = (Style)FindResource("PillActionButtonStyle"),
            Content = "Обсудить вслух",
            Padding = new Thickness(10, 4, 10, 4)
        };
        DockPanel.SetDock(talkBtn, Dock.Right);
        talkBtn.Click += async (_, _) => await StartVoiceSessionInternalAsync(item.Id);
        topRow.Children.Add(talkBtn);
        stack.Children.Add(topRow);

        stack.Children.Add(new TextBlock
        {
            Text = string.IsNullOrWhiteSpace(item.Title) ? "Ожидает решения" : item.Title,
            Foreground = new SolidColorBrush(Color.FromRgb(248, 250, 252)),
            FontSize = 14,
            FontWeight = FontWeights.SemiBold,
            TextWrapping = TextWrapping.Wrap,
            Margin = new Thickness(0, 5, 0, 3)
        });

        if (!string.IsNullOrWhiteSpace(item.Summary))
        {
            stack.Children.Add(new TextBlock
            {
                Text = item.Summary,
                Foreground = new SolidColorBrush(Color.FromRgb(203, 213, 225)),
                FontSize = 13,
                TextWrapping = TextWrapping.Wrap,
                MaxHeight = 62,
                TextTrimming = TextTrimming.CharacterEllipsis
            });
        }

        return new Border
        {
            Background = new SolidColorBrush(Color.FromArgb(195, 15, 23, 42)),
            BorderBrush = new SolidColorBrush(Color.FromArgb(55, 56, 189, 248)),
            BorderThickness = new Thickness(1),
            CornerRadius = new CornerRadius(14),
            Padding = new Thickness(12, 10, 12, 10),
            Margin = new Thickness(0, 0, 0, 8),
            Child = stack
        };
    }

    private UIElement BuildMailCard(BriefMailItem mail)
    {
        var stack = new StackPanel();
        var topRow = new DockPanel { LastChildFill = false };
        topRow.Children.Add(new TextBlock
        {
            Text = string.IsNullOrWhiteSpace(mail.Sender) ? "Входящее письмо" : mail.Sender,
            Foreground = new SolidColorBrush(Color.FromRgb(212, 185, 130)),
            FontSize = 13,
            FontWeight = FontWeights.SemiBold,
            VerticalAlignment = VerticalAlignment.Center
        });

        var readBtn = new Button
        {
            Style = (Style)FindResource("PillActionButtonStyle"),
            Content = "Зачитать",
            Padding = new Thickness(10, 4, 10, 4)
        };
        DockPanel.SetDock(readBtn, Dock.Right);
        readBtn.Click += async (_, _) => await StartVoiceSessionInternalAsync(mail.Id);
        topRow.Children.Add(readBtn);
        stack.Children.Add(topRow);

        stack.Children.Add(new TextBlock
        {
            Text = string.IsNullOrWhiteSpace(mail.Subject) ? "(Без темы)" : mail.Subject,
            Foreground = new SolidColorBrush(Color.FromRgb(248, 250, 252)),
            FontSize = 13.5,
            TextWrapping = TextWrapping.Wrap,
            Margin = new Thickness(0, 4, 0, 0)
        });

        return new Border
        {
            Background = new SolidColorBrush(Color.FromArgb(195, 15, 23, 42)),
            BorderBrush = new SolidColorBrush(Color.FromArgb(45, 212, 185, 130)),
            BorderThickness = new Thickness(1),
            CornerRadius = new CornerRadius(14),
            Padding = new Thickness(12, 10, 12, 10),
            Margin = new Thickness(0, 0, 0, 8),
            Child = stack
        };
    }

    private void SetExpandedMode(bool expand)
    {
        _isExpanded = expand;
        DeckPanel.Visibility = expand ? Visibility.Visible : Visibility.Collapsed;
        ExpandToggleBtn.Content = expand ? "Сфера" : "Пульт";
        Width = expand ? ExpandedWidth : CompactWidth;
        Height = expand ? ExpandedHeight : CompactHeight;
        PositionOnMonitor(_dockedOnDisplay4);
    }

    private void ToggleMonitorDock()
    {
        _dockedOnDisplay4 = !_dockedOnDisplay4;
        MonitorJumpBtn.Content = _dockedOnDisplay4 ? "Осн" : "D4";
        PositionOnMonitor(_dockedOnDisplay4);
    }

    private void PositionOnMonitor(bool toDisplay4)
    {
        var screens = System.Windows.Forms.Screen.AllScreens;
        System.Windows.Forms.Screen? target = null;
        if (toDisplay4)
        {
            target = screens.FirstOrDefault(s =>
                (s.Bounds.Width == 1920 && s.Bounds.Height == 720) ||
                s.DeviceName.Contains("DISPLAY4", StringComparison.OrdinalIgnoreCase));
        }
        target ??= System.Windows.Forms.Screen.PrimaryScreen ?? screens.FirstOrDefault();
        if (target is null) return;

        // Пересчёт физических пикселей монитора в WPF DIP с учётом DPI текущего окна
        var dpi = VisualTreeHelper.GetDpi(this);
        double scaleX = dpi.DpiScaleX > 0 ? dpi.DpiScaleX : 1.0;
        double scaleY = dpi.DpiScaleY > 0 ? dpi.DpiScaleY : 1.0;

        double workRight = target.WorkingArea.Right / scaleX;
        double workBottom = target.WorkingArea.Bottom / scaleY;
        double workLeft = target.WorkingArea.Left / scaleX;
        double workTop = target.WorkingArea.Top / scaleY;

        Left = Math.Max(workLeft + 12, workRight - Width - 18);
        Top = Math.Max(workTop + 12, workBottom - Height - 18);
    }

    private void SyncDrivingModeButton()
    {
        DrivingModeBtn.Content = _client.DrivingMode ? "В дороге: ВКЛ" : "В дороге: ВЫКЛ";
    }

    public void ShowWithoutStealingFocus()
    {
        ShowActivated = false;
        if (!IsVisible) Show();
        WindowState = WindowState.Normal;
    }

    public void RestoreAndFocus()
    {
        ShowActivated = true;
        if (!IsVisible) Show();
        WindowState = WindowState.Normal;
        Activate();
    }

    private void RootFrame_MouseLeftButtonDown(object sender, MouseButtonEventArgs e)
    {
        if (e.ButtonState == MouseButtonState.Pressed)
        {
            try { DragMove(); } catch { }
        }
    }

    private void OrbContainer_MouseLeftButtonDown(object sender, MouseButtonEventArgs e)
    {
        e.Handled = true;
    }

    private void OrbContainer_MouseLeftButtonUp(object sender, MouseButtonEventArgs e)
    {
        e.Handled = true;
        _ = ToggleVoiceSessionAsync();
    }

    private void VoiceToggleBtn_Click(object sender, RoutedEventArgs e) => _ = ToggleVoiceSessionAsync();

    private void MonitorJumpBtn_Click(object sender, RoutedEventArgs e) => ToggleMonitorDock();

    private void ExpandToggleBtn_Click(object sender, RoutedEventArgs e) => SetExpandedMode(!_isExpanded);

    private void HideToTrayBtn_Click(object sender, RoutedEventArgs e) => Hide();

    private async void DrivingModeBtn_Click(object sender, RoutedEventArgs e)
    {
        await _client.ToggleDrivingModeAsync();
        SyncDrivingModeButton();
    }

    private void RebindHotkeyBtn_Click(object sender, RoutedEventArgs e)
    {
        _capturingNewHotkey = !_capturingNewHotkey;
        if (_capturingNewHotkey)
        {
            IntPtr hwnd = new WindowInteropHelper(this).Handle;
            Win32SystemProbe.UnregisterHotKey(hwnd, HotkeyIdPrimary);
            Win32SystemProbe.UnregisterHotKey(hwnd, HotkeyIdSecondaryPause);
            RebindHotkeyBtn.Content = "Нажми клавишу... (Esc — отмена)";
            CapsuleSubtitleText.Text = "Нажми удобную одиночную клавишу: Scroll Lock, Pause, Insert или F6–F12";
        }
        else
        {
            RegisterGlobalHotkeys();
            SyncHotkeyLabels();
        }
    }

    private void Window_PreviewKeyDown(object sender, KeyEventArgs e)
    {
        if (!_capturingNewHotkey) return;
        e.Handled = true;

        Key key = e.Key == Key.System ? e.SystemKey : e.Key;
        if (key == Key.Escape)
        {
            _capturingNewHotkey = false;
            RegisterGlobalHotkeys();
            SyncHotkeyLabels();
            CapsuleSubtitleText.Text = $"Сохранена клавиша {_primaryHotkey.DisplayLabel}";
            return;
        }

        if (key is Key.LeftAlt or Key.RightAlt or Key.LeftCtrl or Key.RightCtrl or Key.LeftShift or Key.RightShift or Key.LWin or Key.RWin)
        {
            return;
        }

        uint mods = 0;
        var parts = new List<string>();
        if (Keyboard.Modifiers.HasFlag(ModifierKeys.Control)) { mods |= Win32SystemProbe.MOD_CONTROL; parts.Add("Ctrl"); }
        if (Keyboard.Modifiers.HasFlag(ModifierKeys.Alt)) { mods |= Win32SystemProbe.MOD_ALT; parts.Add("Alt"); }
        if (Keyboard.Modifiers.HasFlag(ModifierKeys.Shift)) { mods |= Win32SystemProbe.MOD_SHIFT; parts.Add("Shift"); }

        uint vk = (uint)KeyInterop.VirtualKeyFromKey(key);
        var check = JarvisCoreLogic.ValidateCustomHotkey(mods, vk);
        if (!check.Ok)
        {
            CapsuleSubtitleText.Text = "Буквы и пробел без Alt/Ctrl заняты набором текста — нажми Scroll Lock, Pause, Insert или F6–F12";
            return;
        }

        string keyName = vk switch
        {
            Win32SystemProbe.VK_SCROLL => "Scroll Lock",
            Win32SystemProbe.VK_PAUSE => "Pause",
            0x2D => "Insert",
            0x5D => "Menu",
            _ => key.ToString()
        };
        parts.Add(keyName);
        _primaryHotkey = new HotkeySpec(mods, vk, string.Join("+", parts));
        _capturingNewHotkey = false;

        SavePrimaryHotkey();
        RegisterGlobalHotkeys();
        SyncHotkeyLabels();
        CapsuleSubtitleText.Text = $"Готово — теперь эфир включается клавишей {_primaryHotkey.DisplayLabel}";
    }

    private async void RefreshBriefBtn_Click(object sender, RoutedEventArgs e) => await _client.RefreshBriefAsync();

    private async void SendQuickCommandBtn_Click(object sender, RoutedEventArgs e) => await SubmitQuickTextAsync();

    private async void QuickCommandInput_KeyDown(object sender, KeyEventArgs e)
    {
        if (e.Key == Key.Enter)
        {
            e.Handled = true;
            await SubmitQuickTextAsync();
        }
    }

    private async Task SubmitQuickTextAsync()
    {
        string text = QuickCommandInput.Text.Trim();
        if (string.IsNullOrEmpty(text)) return;
        QuickCommandInput.Clear();
        LastUserTranscriptText.Text = $"Ты написал: «{text}»";
        LastUserTranscriptText.Visibility = Visibility.Visible;
        await _client.SendTextTurnAsync(text);
    }

    private void MainWindow_Closing(object? sender, System.ComponentModel.CancelEventArgs e)
    {
        if (!_cleanedUp)
        {
            // Обычное закрытие по Alt+F4 просто прячет сферу в системный трей
            e.Cancel = true;
            Hide();
        }
    }

    public void CleanupAllResources()
    {
        if (_cleanedUp) return;
        _cleanedUp = true;

        _animTimer.Stop();
        _briefPollTimer.Stop();

        IntPtr hwnd = new WindowInteropHelper(this).Handle;
        if (hwnd != IntPtr.Zero)
        {
            Win32SystemProbe.UnregisterHotKey(hwnd, HotkeyIdPrimary);
            Win32SystemProbe.UnregisterHotKey(hwnd, HotkeyIdSecondaryPause);
            Win32SystemProbe.UnregisterHotKey(hwnd, HotkeyIdBackupAltJ);
        }
        _hwndSource?.RemoveHook(WndProc);

        _recorder.Dispose();
        _player.Dispose();
        _client.Dispose();

        if (_trayIcon is not null)
        {
            _trayIcon.Visible = false;
            _trayIcon.Dispose();
            _trayIcon = null;
        }
        if (_trayIconHandle != IntPtr.Zero)
        {
            DestroyIcon(_trayIconHandle);
            _trayIconHandle = IntPtr.Zero;
        }
    }
}

using System.Threading;
using System.Windows;

namespace AlfaJarvis.App;

public partial class App : Application
{
    private const string MutexName = @"Local\AlfaJarvis_SingleInstance_v1";
    private const string WakeEventName = @"Local\AlfaJarvis_ShowEvent_v1";

    private Mutex? _instanceMutex;
    private EventWaitHandle? _wakeEvent;
    private CancellationTokenSource? _ipcCts;
    private MainWindow? _mainWindow;

    protected override void OnStartup(StartupEventArgs e)
    {
        base.OnStartup(e);

        _instanceMutex = new Mutex(true, MutexName, out bool createdNew);
        _wakeEvent = new EventWaitHandle(false, EventResetMode.AutoReset, WakeEventName);

        if (!createdNew)
        {
            _wakeEvent.Set();
            Shutdown(0);
            return;
        }

        _mainWindow = new MainWindow();
        MainWindow = _mainWindow;
        _mainWindow.Show();

        _ipcCts = new CancellationTokenSource();
        var token = _ipcCts.Token;
        _ = Task.Run(() =>
        {
            while (!token.IsCancellationRequested)
            {
                if (_wakeEvent.WaitOne(1000))
                {
                    Dispatcher.Invoke(() => _mainWindow?.RestoreAndFocus());
                }
            }
        }, token);
    }

    protected override void OnExit(ExitEventArgs e)
    {
        _ipcCts?.Cancel();
        _mainWindow?.CleanupAllResources();
        _wakeEvent?.Dispose();
        if (_instanceMutex is not null)
        {
            try { _instanceMutex.ReleaseMutex(); } catch { }
            _instanceMutex.Dispose();
        }
        base.OnExit(e);
    }
}

using System.Collections.Concurrent;
using System.Runtime.InteropServices;
using AlfaJarvis.Core;
using Microsoft.Win32;

namespace AlfaJarvis.App;

[StructLayout(LayoutKind.Sequential)]
internal struct WaveFormatEx
{
    public ushort wFormatTag;
    public ushort nChannels;
    public uint nSamplesPerSec;
    public uint nAvgBytesPerSec;
    public ushort nBlockAlign;
    public ushort wBitsPerSample;
    public ushort cbSize;

    public static WaveFormatEx Pcm(int sampleRate, short channels = 1, short bits = 16)
    {
        ushort blockAlign = (ushort)(channels * (bits / 8));
        return new WaveFormatEx
        {
            wFormatTag = 1, // WAVE_FORMAT_PCM
            nChannels = (ushort)channels,
            nSamplesPerSec = (uint)sampleRate,
            nAvgBytesPerSec = (uint)(sampleRate * blockAlign),
            nBlockAlign = blockAlign,
            wBitsPerSample = (ushort)bits,
            cbSize = 0
        };
    }
}

[StructLayout(LayoutKind.Sequential)]
internal struct WaveHdr
{
    public IntPtr lpData;
    public uint dwBufferLength;
    public uint dwBytesRecorded;
    public IntPtr dwUser;
    public uint dwFlags;
    public uint dwLoops;
    public IntPtr lpNext;
    public IntPtr reserved;
}

internal static class WinMmNative
{
    public const uint WAVE_MAPPER = unchecked((uint)-1);
    public const uint CALLBACK_FUNCTION = 0x00030000;
    public const uint CALLBACK_NULL = 0x00000000;
    public const int MM_WIM_DATA = 0x3C0;
    public const uint WHDR_DONE = 0x00000001;

    public delegate void WaveInProc(IntPtr hwi, int uMsg, IntPtr dwInstance, IntPtr dwParam1, IntPtr dwParam2);

    [DllImport("winmm.dll")]
    public static extern int waveInOpen(out IntPtr phwi, uint uDeviceID, ref WaveFormatEx pwfx, WaveInProc dwCallback, IntPtr dwInstance, uint fdwOpen);

    [DllImport("winmm.dll")]
    public static extern int waveInPrepareHeader(IntPtr hwi, IntPtr pwh, int cbwh);

    [DllImport("winmm.dll")]
    public static extern int waveInUnprepareHeader(IntPtr hwi, IntPtr pwh, int cbwh);

    [DllImport("winmm.dll")]
    public static extern int waveInAddBuffer(IntPtr hwi, IntPtr pwh, int cbwh);

    [DllImport("winmm.dll")]
    public static extern int waveInStart(IntPtr hwi);

    [DllImport("winmm.dll")]
    public static extern int waveInReset(IntPtr hwi);

    [DllImport("winmm.dll")]
    public static extern int waveInClose(IntPtr hwi);

    [DllImport("winmm.dll")]
    public static extern int waveOutOpen(out IntPtr phwo, uint uDeviceID, ref WaveFormatEx pwfx, IntPtr dwCallback, IntPtr dwInstance, uint fdwOpen);

    [DllImport("winmm.dll")]
    public static extern int waveOutPrepareHeader(IntPtr hwo, IntPtr pwh, int cbwh);

    [DllImport("winmm.dll")]
    public static extern int waveOutUnprepareHeader(IntPtr hwo, IntPtr pwh, int cbwh);

    [DllImport("winmm.dll")]
    public static extern int waveOutWrite(IntPtr hwo, IntPtr pwh, int cbwh);

    [DllImport("winmm.dll")]
    public static extern int waveOutReset(IntPtr hwo);

    [DllImport("winmm.dll")]
    public static extern int waveOutClose(IntPtr hwo);
}

public sealed class WinMmRecorder : IDisposable
{
    private const int BufferCount = 5;
    private const int BufferBytes = 2048; // 64 ms @ 16kHz 16-bit mono

    private IntPtr _hWaveIn = IntPtr.Zero;
    private readonly WinMmNative.WaveInProc _callbackDelegate;
    private readonly List<(IntPtr HdrPtr, GCHandle DataPin, byte[] ManagedBuf)> _buffers = [];
    private volatile bool _running;

    public event Action<byte[], double>? OnFrameCaptured;

    public WinMmRecorder()
    {
        _callbackDelegate = WaveInCallback; // Держим ссылку в поле экземпляра от сборки GC!
    }

    public bool Start(int sampleRate = 16000)
    {
        if (_running) return true;
        var fmt = WaveFormatEx.Pcm(sampleRate, 1, 16);
        int rc = WinMmNative.waveInOpen(out _hWaveIn, WinMmNative.WAVE_MAPPER, ref fmt, _callbackDelegate, IntPtr.Zero, WinMmNative.CALLBACK_FUNCTION);
        if (rc != 0 || _hWaveIn == IntPtr.Zero) return false;

        _running = true;
        int hdrSize = Marshal.SizeOf<WaveHdr>();
        for (int i = 0; i < BufferCount; i++)
        {
            byte[] buf = new byte[BufferBytes];
            GCHandle pin = GCHandle.Alloc(buf, GCHandleType.Pinned);
            var hdr = new WaveHdr
            {
                lpData = pin.AddrOfPinnedObject(),
                dwBufferLength = BufferBytes
            };
            IntPtr hdrPtr = Marshal.AllocHGlobal(hdrSize);
            Marshal.StructureToPtr(hdr, hdrPtr, false);
            WinMmNative.waveInPrepareHeader(_hWaveIn, hdrPtr, hdrSize);
            WinMmNative.waveInAddBuffer(_hWaveIn, hdrPtr, hdrSize);
            _buffers.Add((hdrPtr, pin, buf));
        }

        WinMmNative.waveInStart(_hWaveIn);
        return true;
    }

    private void WaveInCallback(IntPtr hwi, int uMsg, IntPtr dwInstance, IntPtr dwParam1, IntPtr dwParam2)
    {
        if (uMsg != WinMmNative.MM_WIM_DATA || !_running || dwParam1 == IntPtr.Zero) return;
        try
        {
            var hdr = Marshal.PtrToStructure<WaveHdr>(dwParam1);
            int recorded = (int)hdr.dwBytesRecorded;
            if (recorded > 1)
            {
                byte[] copy = new byte[recorded];
                Marshal.Copy(hdr.lpData, copy, 0, recorded);
                double rms = JarvisCoreLogic.ComputePcm16Rms(copy);
                OnFrameCaptured?.Invoke(copy, rms);
            }
            if (_running && _hWaveIn != IntPtr.Zero)
            {
                WinMmNative.waveInAddBuffer(_hWaveIn, dwParam1, Marshal.SizeOf<WaveHdr>());
            }
        }
        catch
        {
            // Никогда не бросаем исключения из нативного callback в winmm.dll
        }
    }

    public void Stop()
    {
        if (!_running) return;
        _running = false;
        if (_hWaveIn != IntPtr.Zero)
        {
            WinMmNative.waveInReset(_hWaveIn);
            int hdrSize = Marshal.SizeOf<WaveHdr>();
            foreach (var (hdrPtr, pin, _) in _buffers)
            {
                WinMmNative.waveInUnprepareHeader(_hWaveIn, hdrPtr, hdrSize);
                Marshal.FreeHGlobal(hdrPtr);
                if (pin.IsAllocated) pin.Free();
            }
            _buffers.Clear();
            WinMmNative.waveInClose(_hWaveIn);
            _hWaveIn = IntPtr.Zero;
        }
    }

    public void Dispose() => Stop();
}

public sealed class WinMmPlayer : IDisposable
{
    private IntPtr _hWaveOut = IntPtr.Zero;
    private int _currentRate;
    private readonly object _lock = new();
    private readonly ConcurrentQueue<(IntPtr HdrPtr, GCHandle DataPin)> _inflight = new();
    private readonly CancellationTokenSource _cts = new();

    public double CurrentEnergy { get; private set; }
    public bool IsPlaying => !_inflight.IsEmpty;

    public WinMmPlayer()
    {
        _ = Task.Run(ReclaimLoopAsync);
    }

    private void EnsureOpened(int sampleRate)
    {
        if (_hWaveOut != IntPtr.Zero && _currentRate == sampleRate) return;
        CloseDevice();
        var fmt = WaveFormatEx.Pcm(sampleRate, 1, 16);
        int rc = WinMmNative.waveOutOpen(out _hWaveOut, WinMmNative.WAVE_MAPPER, ref fmt, IntPtr.Zero, IntPtr.Zero, WinMmNative.CALLBACK_NULL);
        if (rc == 0) _currentRate = sampleRate;
    }

    public void EnqueuePcm(byte[] rawBytes, int sampleRate = 24000)
    {
        byte[] even = JarvisCoreLogic.TrimToEvenPcmBytes(rawBytes);
        if (even.Length == 0) return;

        CurrentEnergy = Math.Min(1.0, JarvisCoreLogic.ComputePcm16Rms(even) * 4.2 + 0.14);

        lock (_lock)
        {
            EnsureOpened(sampleRate);
            if (_hWaveOut == IntPtr.Zero) return;

            GCHandle pin = GCHandle.Alloc(even, GCHandleType.Pinned);
            int hdrSize = Marshal.SizeOf<WaveHdr>();
            var hdr = new WaveHdr
            {
                lpData = pin.AddrOfPinnedObject(),
                dwBufferLength = (uint)even.Length
            };
            IntPtr hdrPtr = Marshal.AllocHGlobal(hdrSize);
            Marshal.StructureToPtr(hdr, hdrPtr, false);
            WinMmNative.waveOutPrepareHeader(_hWaveOut, hdrPtr, hdrSize);
            WinMmNative.waveOutWrite(_hWaveOut, hdrPtr, hdrSize);
            _inflight.Enqueue((hdrPtr, pin));
        }
    }

    public void FlushImmediately()
    {
        lock (_lock)
        {
            if (_hWaveOut != IntPtr.Zero)
                WinMmNative.waveOutReset(_hWaveOut);
            DrainCompleted(forceAll: true);
            CurrentEnergy = 0.0;
        }
    }

    private void DrainCompleted(bool forceAll)
    {
        int hdrSize = Marshal.SizeOf<WaveHdr>();
        int count = _inflight.Count;
        for (int i = 0; i < count; i++)
        {
            if (!_inflight.TryPeek(out var item)) break;
            var hdr = Marshal.PtrToStructure<WaveHdr>(item.HdrPtr);
            if (!forceAll && (hdr.dwFlags & WinMmNative.WHDR_DONE) == 0) break;

            if (_inflight.TryDequeue(out var doneItem))
            {
                if (_hWaveOut != IntPtr.Zero)
                    WinMmNative.waveOutUnprepareHeader(_hWaveOut, doneItem.HdrPtr, hdrSize);
                Marshal.FreeHGlobal(doneItem.HdrPtr);
                if (doneItem.DataPin.IsAllocated) doneItem.DataPin.Free();
            }
        }
    }

    private async Task ReclaimLoopAsync()
    {
        while (!_cts.IsCancellationRequested)
        {
            lock (_lock) { DrainCompleted(forceAll: false); }
            if (_inflight.IsEmpty) CurrentEnergy *= 0.85;
            await Task.Delay(40).ConfigureAwait(false);
        }
    }

    private void CloseDevice()
    {
        if (_hWaveOut != IntPtr.Zero)
        {
            WinMmNative.waveOutReset(_hWaveOut);
            DrainCompleted(forceAll: true);
            WinMmNative.waveOutClose(_hWaveOut);
            _hWaveOut = IntPtr.Zero;
        }
    }

    public void Dispose()
    {
        _cts.Cancel();
        lock (_lock) { CloseDevice(); }
    }
}

public static class Win32SystemProbe
{
    [StructLayout(LayoutKind.Sequential)]
    private struct LastInputInfo
    {
        public uint cbSize;
        public uint dwTime;
    }

    [DllImport("user32.dll")]
    private static extern bool GetLastInputInfo(ref LastInputInfo plii);

    [DllImport("kernel32.dll")]
    private static extern uint GetTickCount();

    public const int WM_HOTKEY = 0x0312;
    public const uint MOD_ALT = 0x0001;
    public const uint MOD_CONTROL = 0x0002;
    public const uint MOD_SHIFT = 0x0004;
    public const uint MOD_NOREPEAT = 0x4000;
    public const uint VK_J = 0x4A;
    public const uint VK_SCROLL = 0x91;
    public const uint VK_PAUSE = 0x13;

    [DllImport("user32.dll")]
    public static extern bool RegisterHotKey(IntPtr hWnd, int id, uint fsModifiers, uint vk);

    [DllImport("user32.dll")]
    public static extern bool UnregisterHotKey(IntPtr hWnd, int id);

    public static int GetIdleSeconds()
    {
        var lii = new LastInputInfo { cbSize = (uint)Marshal.SizeOf<LastInputInfo>() };
        if (!GetLastInputInfo(ref lii)) return 0;
        uint delta = JarvisCoreLogic.ComputeUnsignedIdleMillis(GetTickCount(), lii.dwTime);
        return (int)(delta / 1000u);
    }

    public static bool IsOtherAppUsingMicrophone()
    {
        try
        {
            const string baseKey = @"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\microphone";
            using var root = Registry.CurrentUser.OpenSubKey(baseKey);
            if (root is null) return false;
            return HasActiveCaptureSubKey(root);
        }
        catch
        {
            return false;
        }
    }

    private static bool HasActiveCaptureSubKey(RegistryKey key)
    {
        foreach (string subName in key.GetSubKeyNames())
        {
            using var sub = key.OpenSubKey(subName);
            if (sub is null) continue;
            if (subName.Contains("AlfaJarvis", StringComparison.OrdinalIgnoreCase)) continue;

            object? stopObj = sub.GetValue("LastUsedTimeStop");
            object? startObj = sub.GetValue("LastUsedTimeStart");
            if (stopObj is long stopVal && startObj is long startVal && startVal > 0 && stopVal == 0)
            {
                return true;
            }
            if (subName.Equals("NonPackaged", StringComparison.OrdinalIgnoreCase) && HasActiveCaptureSubKey(sub))
            {
                return true;
            }
        }
        return false;
    }
}

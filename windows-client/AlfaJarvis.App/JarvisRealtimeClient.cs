using System.Diagnostics;
using System.IO;
using System.Net.Http;
using System.Net.Http.Headers;
using System.Net.WebSockets;
using System.Text;
using System.Text.Json;
using AlfaJarvis.Core;

namespace AlfaJarvis.App;

public sealed class JarvisRealtimeClient : IDisposable
{
    private readonly string _httpsBaseUrl;
    private readonly string _wssBaseUrl;
    private readonly string _ownerToken;
    private readonly string _pcBridgeToken;
    private readonly HttpClient _http = new() { Timeout = TimeSpan.FromSeconds(10) };
    private readonly CancellationTokenSource _lifetimeCts = new();

    private ClientWebSocket? _voiceWs;
    private CancellationTokenSource? _voiceCts;
    private int _currentSampleRate = 24000;

    public bool IsVoiceConnected => _voiceWs?.State == WebSocketState.Open;
    public bool DrivingMode { get; private set; }

    public event Action<string>? OnStatusChanged;
    public event Action<string>? OnAssistantReply;
    public event Action<string>? OnUserTranscript;
    public event Action<byte[], int>? OnTtsAudioChunk;
    public event Action? OnBargeInStop;
    public event Action<List<BriefSessionItem>, List<BriefMailItem>>? OnBriefUpdated;
    public event Action<string, string>? OnProactiveAlert;

    public JarvisRealtimeClient()
    {
        _httpsBaseUrl = Environment.GetEnvironmentVariable("JARVIS_BASE_URL") ?? "https://app.example.com";
        _wssBaseUrl = _httpsBaseUrl.Replace("https://", "wss://").Replace("http://", "ws://");
        _ownerToken = ReadTokenFile(@"/workspace/project");
        _pcBridgeToken = ReadTokenFile(@"/workspace/project");

        if (!string.IsNullOrEmpty(_ownerToken))
            _http.DefaultRequestHeaders.Authorization = new AuthenticationHeaderValue("Bearer", _ownerToken);

        string tz = TimeZoneInfo.Local.Id.Contains("Sakhalin", StringComparison.OrdinalIgnoreCase) || TimeZoneInfo.Local.BaseUtcOffset.Hours == 11
            ? "Asia/Sakhalin"
            : "Europe/Moscow";
        _http.DefaultRequestHeaders.TryAddWithoutValidation("X-Owner-TZ", tz);
    }

    private static string ReadTokenFile(string path)
    {
        try { return File.Exists(path) ? File.ReadAllText(path, Encoding.UTF8).Trim() : ""; }
        catch { return ""; }
    }

    public void StartBackgroundBridge()
    {
        if (!string.IsNullOrEmpty(_pcBridgeToken))
            _ = Task.Run(() => RunPcBridgeLoopAsync(_lifetimeCts.Token));
    }

    public async Task RefreshBriefAsync()
    {
        try
        {
            using var resp = await _http.GetAsync($"{_httpsBaseUrl}/api/brief").ConfigureAwait(false);
            if (!resp.IsSuccessStatusCode) return;
            string raw = await resp.Content.ReadAsStringAsync().ConfigureAwait(false);
            using var doc = JsonDocument.Parse(raw);
            var root = doc.RootElement;
            if (root.TryGetProperty("driving_mode", out var dm))
                DrivingMode = dm.ValueKind == JsonValueKind.True;

            var sessions = new List<BriefSessionItem>();
            var mails = new List<BriefMailItem>();
            if (root.TryGetProperty("brief", out var brief))
            {
                if (brief.TryGetProperty("ai_sessions", out var sArr) && sArr.ValueKind == JsonValueKind.Array)
                {
                    foreach (var s in sArr.EnumerateArray())
                    {
                        sessions.Add(new BriefSessionItem(
                            s.GetPropertyOrDefault("id"),
                            s.GetPropertyOrDefault("provider"),
                            s.GetPropertyOrDefault("project"),
                            s.GetPropertyOrDefault("title"),
                            s.GetPropertyOrDefault("kind"),
                            s.GetPropertyOrDefault("summary")
                        ));
                    }
                }
                if (brief.TryGetProperty("important_emails", out var mArr) && mArr.ValueKind == JsonValueKind.Array)
                {
                    foreach (var m in mArr.EnumerateArray())
                    {
                        mails.Add(new BriefMailItem(
                            m.GetPropertyOrDefault("id"),
                            m.GetPropertyOrDefault("sender"),
                            m.GetPropertyOrDefault("subject")
                        ));
                    }
                }
            }
            OnBriefUpdated?.Invoke(sessions, mails);
        }
        catch
        {
            // Сетевой сбой не должен ронять нативное окно
        }
    }

    public async Task ToggleDrivingModeAsync()
    {
        DrivingMode = !DrivingMode;
        try
        {
            string body = JsonSerializer.Serialize(new { driving_mode = DrivingMode });
            using var content = new StringContent(body, Encoding.UTF8, "application/json");
            await _http.PostAsync($"{_httpsBaseUrl}/api/prefs", content).ConfigureAwait(false);
        }
        catch { }
    }

    public async Task StartVoiceSessionAsync(string focusCardId = "")
    {
        await StopVoiceSessionAsync().ConfigureAwait(false);
        _voiceCts = new CancellationTokenSource();
        var ws = new ClientWebSocket();
        ws.Options.SetRequestHeader("Authorization", $"Bearer {_ownerToken}");
        string tz = TimeZoneInfo.Local.BaseUtcOffset.Hours == 11 ? "Asia/Sakhalin" : "Europe/Moscow";
        string uri = $"{_wssBaseUrl}/ws/voice?tz={Uri.EscapeDataString(tz)}&card={Uri.EscapeDataString(focusCardId)}";

        OnStatusChanged?.Invoke("Подключаю живой эфир...");
        await ws.ConnectAsync(new Uri(uri), _voiceCts.Token).ConfigureAwait(false);
        _voiceWs = ws;
        OnStatusChanged?.Invoke("Живой эфир активен — говори в любой момент (повторное нажатие — пауза)");
        _ = Task.Run(() => ReceiveVoiceLoopAsync(ws, _voiceCts.Token));
    }

    public async Task StopVoiceSessionAsync()
    {
        var cts = _voiceCts;
        _voiceCts = null;
        if (cts is not null) await cts.CancelAsync().ConfigureAwait(false);

        var ws = _voiceWs;
        _voiceWs = null;
        if (ws is not null)
        {
            try
            {
                if (ws.State == WebSocketState.Open)
                    await ws.CloseAsync(WebSocketCloseStatus.NormalClosure, "bye", CancellationToken.None).ConfigureAwait(false);
            }
            catch { }
            ws.Dispose();
        }
        OnStatusChanged?.Invoke("Режим ожидания — нажми Scroll Lock (или Pause) либо кликни по сфере");
    }

    public async Task SendPcm16FrameAsync(byte[] pcm16Bytes)
    {
        var ws = _voiceWs;
        var cts = _voiceCts;
        if (ws is null || cts is null || ws.State != WebSocketState.Open) return;
        try
        {
            await ws.SendAsync(pcm16Bytes, WebSocketMessageType.Binary, true, cts.Token).ConfigureAwait(false);
        }
        catch { }
    }

    public async Task SendTextTurnAsync(string text)
    {
        if (string.IsNullOrWhiteSpace(text)) return;
        if (!IsVoiceConnected)
            await StartVoiceSessionAsync().ConfigureAwait(false);

        var ws = _voiceWs;
        var cts = _voiceCts;
        if (ws is null || cts is null || ws.State != WebSocketState.Open) return;
        string json = JsonSerializer.Serialize(new { type = "text_turn", text = text.Trim() });
        await ws.SendAsync(Encoding.UTF8.GetBytes(json), WebSocketMessageType.Text, true, cts.Token).ConfigureAwait(false);
    }

    private async Task ReceiveVoiceLoopAsync(ClientWebSocket ws, CancellationToken ct)
    {
        byte[] buf = new byte[65536];
        using var ms = new MemoryStream();
        try
        {
            while (!ct.IsCancellationRequested && ws.State == WebSocketState.Open)
            {
                ms.SetLength(0);
                WebSocketReceiveResult res;
                do
                {
                    res = await ws.ReceiveAsync(buf, ct).ConfigureAwait(false);
                    if (res.MessageType == WebSocketMessageType.Close) return;
                    ms.Write(buf, 0, res.Count);
                } while (!res.EndOfMessage);

                if (res.MessageType == WebSocketMessageType.Binary)
                {
                    OnTtsAudioChunk?.Invoke(ms.ToArray(), _currentSampleRate);
                }
                else if (res.MessageType == WebSocketMessageType.Text)
                {
                    string json = Encoding.UTF8.GetString(ms.ToArray());
                    using var doc = JsonDocument.Parse(json);
                    var root = doc.RootElement;
                    string type = root.GetPropertyOrDefault("type");
                    if (type == "barge_in_stop")
                    {
                        OnBargeInStop?.Invoke();
                        OnStatusChanged?.Invoke("Слушаю тебя...");
                    }
                    else if (type == "user_transcript")
                    {
                        string t = root.GetPropertyOrDefault("text");
                        OnUserTranscript?.Invoke(t);
                        OnStatusChanged?.Invoke($"Ты: «{t}»");
                    }
                    else if (type == "assistant_text")
                    {
                        if (root.TryGetProperty("sample_rate", out var sr) && sr.TryGetInt32(out int rate))
                            _currentSampleRate = rate;
                        OnAssistantReply?.Invoke(root.GetPropertyOrDefault("text"));
                        OnStatusChanged?.Invoke("Джарвис говорит (начни говорить, чтобы перебить)");
                    }
                    else if (type == "brief_refresh")
                    {
                        _ = RefreshBriefAsync();
                    }
                }
            }
        }
        catch { }
    }

    private async Task RunPcBridgeLoopAsync(CancellationToken ct)
    {
        byte[] buf = new byte[32768];
        while (!ct.IsCancellationRequested)
        {
            using var ws = new ClientWebSocket();
            ws.Options.SetRequestHeader("X-PC-Bridge-Token", _pcBridgeToken);
            try
            {
                await ws.ConnectAsync(new Uri($"{_wssBaseUrl}/ws/pc-bridge?host=owner_pc"), ct).ConfigureAwait(false);
                using var hbCts = CancellationTokenSource.CreateLinkedTokenSource(ct);
                var hbTask = Task.Run(async () =>
                {
                    while (!hbCts.IsCancellationRequested && ws.State == WebSocketState.Open)
                    {
                        int idle = Win32SystemProbe.GetIdleSeconds();
                        bool micBusy = !IsVoiceConnected && Win32SystemProbe.IsOtherAppUsingMicrophone();
                        string hb = JsonSerializer.Serialize(new { type = "heartbeat", idle_sec = idle, mic_busy = micBusy });
                        await ws.SendAsync(Encoding.UTF8.GetBytes(hb), WebSocketMessageType.Text, true, hbCts.Token).ConfigureAwait(false);
                        await Task.Delay(10000, hbCts.Token).ConfigureAwait(false);
                    }
                }, hbCts.Token);

                while (!ct.IsCancellationRequested && ws.State == WebSocketState.Open)
                {
                    var res = await ws.ReceiveAsync(buf, ct).ConfigureAwait(false);
                    if (res.MessageType == WebSocketMessageType.Close) break;
                    string raw = Encoding.UTF8.GetString(buf, 0, res.Count);
                    using var doc = JsonDocument.Parse(raw);
                    var root = doc.RootElement;
                    string type = root.GetPropertyOrDefault("type");
                    if (type == "wake_local_session" && root.TryGetProperty("job", out var job))
                    {
                        ExecuteLocalWakeJob(job);
                    }
                    else if (type == "proactive_alert")
                    {
                        string cid = root.GetPropertyOrDefault("card_id");
                        string hl = root.GetPropertyOrDefault("headline");
                        OnProactiveAlert?.Invoke(cid, hl);
                    }
                }
                await hbCts.CancelAsync().ConfigureAwait(false);
            }
            catch
            {
                try { await Task.Delay(6000, ct).ConfigureAwait(false); } catch { break; }
            }
        }
    }

    private void ExecuteLocalWakeJob(JsonElement job)
    {
        try
        {
            string envProjectId = Environment.GetEnvironmentVariable("ANTIGRAVITY_PROJECT_ID") ?? "";
            string jobProjectId = job.GetPropertyOrDefault("project_id");
            var spec = JarvisCoreLogic.BuildLocalWakeSpec(
                job.GetPropertyOrDefault("provider"),
                job.GetPropertyOrDefault("real_session_id"),
                job.GetPropertyOrDefault("instruction"),
                string.IsNullOrWhiteSpace(jobProjectId) ? envProjectId : jobProjectId,
                job.GetPropertyOrDefault("title")
            );
            if (spec.Transport == "antigravity_http")
            {
                string lsAddr = (Environment.GetEnvironmentVariable("ANTIGRAVITY_LS_ADDRESS") ?? "").Trim();
                string csrf = (Environment.GetEnvironmentVariable("ANTIGRAVITY_CSRF_TOKEN") ?? "").Trim();
                if (!string.IsNullOrEmpty(lsAddr) && !string.IsNullOrEmpty(csrf))
                {
                    _ = Task.Run(async () =>
                    {
                        try
                        {
                            using var req = new HttpRequestMessage(HttpMethod.Post, $"http://{lsAddr}/product.v1.ConversationService/CreateConversation")
                            {
                                Content = new StringContent(spec.JsonBody, Encoding.UTF8, "application/json")
                            };
                            req.Headers.TryAddWithoutValidation("Connect-Protocol-Version", "1");
                            req.Headers.TryAddWithoutValidation("x-antigravity-csrf-token", csrf);
                            using var localHttp = new HttpClient { Timeout = TimeSpan.FromSeconds(10) };
                            await localHttp.SendAsync(req).ConfigureAwait(false);
                        }
                        catch { }
                    });
                }
                return;
            }
            if (spec.Transport == "subprocess_argv" && spec.Argv.Length >= 4)
            {
                string cwd = job.GetPropertyOrDefault("cwd");
                var psi = new ProcessStartInfo
                {
                    FileName = spec.Argv[0],
                    CreateNoWindow = true,
                    UseShellExecute = false,
                    WorkingDirectory = Directory.Exists(cwd) ? cwd : Environment.GetFolderPath(Environment.SpecialFolder.UserProfile)
                };
                for (int i = 1; i < spec.Argv.Length; i++) psi.ArgumentList.Add(spec.Argv[i]);
                Process.Start(psi);
            }
        }
        catch { }
    }

    public void Dispose()
    {
        _lifetimeCts.Cancel();
        _voiceCts?.Cancel();
        _voiceWs?.Dispose();
        _http.Dispose();
    }
}

internal static class JsonElementExt
{
    public static string GetPropertyOrDefault(this JsonElement el, string prop)
    {
        return el.ValueKind == JsonValueKind.Object && el.TryGetProperty(prop, out var val) && val.ValueKind == JsonValueKind.String
            ? val.GetString() ?? ""
            : "";
    }
}

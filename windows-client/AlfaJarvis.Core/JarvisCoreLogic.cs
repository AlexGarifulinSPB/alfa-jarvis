using System.Text.Json;
using System.Text.RegularExpressions;

namespace AlfaJarvis.Core;

public sealed record BriefSessionItem(
    string Id,
    string Provider,
    string Project,
    string Title,
    string Kind,
    string Summary
);

public sealed record BriefMailItem(
    string Id,
    string Sender,
    string Subject
);

public sealed record HotkeySpec(
    uint Modifiers,
    uint VirtualKey,
    string DisplayLabel
);

public static partial class JarvisCoreLogic
{
    private static readonly Regex SafeSessionIdRegex = GeneratedSafeIdRegex();

    [GeneratedRegex("^[A-Za-z0-9][A-Za-z0-9._-]{3,127}$", RegexOptions.Compiled)]
    private static partial Regex GeneratedSafeIdRegex();

    public static bool IsSafeSessionId(string? sessionId) =>
        !string.IsNullOrWhiteSpace(sessionId) && SafeSessionIdRegex.IsMatch(sessionId.Trim());

    public static uint ComputeUnsignedIdleMillis(uint currentTick, uint lastInputTick) =>
        unchecked(currentTick - lastInputTick);

    public static byte[] TrimToEvenPcmBytes(byte[] raw)
    {
        if (raw.Length <= 1) return [];
        byte[] payload = StripWavContainerIfPresent(raw);
        if (payload.Length <= 1) return [];
        int evenLen = payload.Length & ~1;
        return evenLen == payload.Length ? payload : payload[..evenLen];
    }

    public static byte[] StripWavContainerIfPresent(byte[] raw)
    {
        if (raw.Length >= 44 &&
            raw[0] == (byte)'R' && raw[1] == (byte)'I' && raw[2] == (byte)'F' && raw[3] == (byte)'F' &&
            raw[8] == (byte)'W' && raw[9] == (byte)'A' && raw[10] == (byte)'V' && raw[11] == (byte)'E')
        {
            int pos = 12;
            while (pos + 8 <= raw.Length)
            {
                bool isData = raw[pos] == (byte)'d' && raw[pos + 1] == (byte)'a' && raw[pos + 2] == (byte)'t' && raw[pos + 3] == (byte)'a';
                uint chunkSize = BitConverter.ToUInt32(raw, pos + 4);
                int dataStart = pos + 8;
                long dataEndLong = (long)dataStart + chunkSize;
                int dataEnd = (int)Math.Min(raw.Length, dataEndLong);
                if (isData && dataEnd > dataStart)
                {
                    return raw[dataStart..dataEnd];
                }
                long nextPos = dataStart + chunkSize + (chunkSize & 1);
                if (nextPos <= pos || nextPos > raw.Length) break;
                pos = (int)nextPos;
            }
        }
        return raw;
    }

    public static double ComputePcm16Rms(ReadOnlySpan<byte> pcmBytes)
    {
        int samples = pcmBytes.Length / 2;
        if (samples == 0) return 0.0;
        double sumSq = 0;
        for (int i = 0; i < samples * 2; i += 2)
        {
            short sample = (short)(pcmBytes[i] | (pcmBytes[i + 1] << 8));
            double norm = sample / 32768.0;
            sumSq += norm * norm;
        }
        return Math.Sqrt(sumSq / samples);
    }

    public static (string Transport, string[] Argv, string JsonBody) BuildLocalWakeSpec(
        string provider,
        string realSessionId,
        string instruction,
        string projectId = "",
        string title = ""
    )
    {
        string sid = (realSessionId ?? "").Trim();
        if (!IsSafeSessionId(sid))
            throw new ArgumentException("invalid_session_id");

        string instr = (instruction ?? "").Trim();
        if (string.IsNullOrEmpty(instr))
            throw new ArgumentException("empty_instruction");

        string prov = (provider ?? "claude").Trim().ToLowerInvariant();
        if (prov == "antigravity")
        {
            var payload = new Dictionary<string, object>
            {
                ["title"] = string.IsNullOrWhiteSpace(title)
                    ? $"Продолжение сессии {sid[..Math.Min(8, sid.Length)]}"
                    : $"Продолжение (Джарвис): {title}",
                ["tags"] = new[] { "jarvis-voice" },
                ["prompt"] = new[]
                {
                    new Dictionary<string, string>
                    {
                        ["text"] = $"Продолжаем работу по контексту беседы [исходная сессия](conversation://{sid}).\n\nУстное решение владельца через Альфа-Джарвис:\n{instr}"
                    }
                }
            };
            if (!string.IsNullOrWhiteSpace(projectId))
                payload["projectId"] = projectId;
            return ("antigravity_http", [], JsonSerializer.Serialize(payload));
        }

        return ("subprocess_argv", ["claude", "--resume", sid, "-p", instr], "");
    }

    public static bool IsSafeSingleKeyTrigger(uint vk)
    {
        // Scroll Lock (0x91), Pause/Break (0x13), Insert (0x2D), Apps/Menu (0x5D), F6..F24 (0x75..0x87)
        if (vk is 0x91 or 0x13 or 0x2D or 0x5D) return true;
        if (vk >= 0x75 && vk <= 0x87) return true; // F6 - F24
        return false;
    }

    public static (bool Ok, string Reason) ValidateCustomHotkey(uint modifiersWithoutNoRepeat, uint vk)
    {
        if (vk == 0) return (false, "empty_key");
        // Модификаторы сами по себе без клавиши
        if (vk is 0x10 or 0x11 or 0x12 or 0x5B or 0x5C or 0xA0 or 0xA1 or 0xA2 or 0xA3 or 0xA4 or 0xA5)
            return (false, "modifier_only");

        if (modifiersWithoutNoRepeat == 0 && !IsSafeSingleKeyTrigger(vk))
            return (false, "unsafe_single_typing_key");

        return (true, "ok");
    }
}

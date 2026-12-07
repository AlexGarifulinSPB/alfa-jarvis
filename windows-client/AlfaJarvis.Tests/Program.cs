using AlfaJarvis.Core;

static void Assert(bool cond, string msg)
{
    if (!cond) throw new Exception("TEST FAILED: " + msg);
}

// 1. Safe Session ID rejects flag injection & shell characters
Assert(JarvisCoreLogic.IsSafeSessionId("79d6169c-b960-45dd-8093-1da9544a6040"), "valid UUID accepted");
Assert(!JarvisCoreLogic.IsSafeSessionId("--dangerous-flag"), "leading hyphen rejected");
Assert(!JarvisCoreLogic.IsSafeSessionId("bad; rm -rf /"), "shell chars rejected");

// 2. Unsigned 32-bit GetTickCount wrap-around after 24.85 days
uint wrappedNow = 5000u;
uint beforeWrap = uint.MaxValue - 9999u; // 10000 ms before wrap + 5000 ms after = 15000 ms
Assert(JarvisCoreLogic.ComputeUnsignedIdleMillis(wrappedNow, beforeWrap) == 15000u, "wrap-safe tick delta");

// 3. Odd-byte PCM chunk guard & RMS calculation
byte[] oddChunk = [0x00, 0x40, 0x00, 0x40, 0xFF];
byte[] trimmed = JarvisCoreLogic.TrimToEvenPcmBytes(oddChunk);
Assert(trimmed.Length == 4, "odd byte trimmed to even PCM16 boundary");
Assert(JarvisCoreLogic.ComputePcm16Rms(trimmed) > 0.2, "non-zero PCM16 RMS");

// 4. Wake command builder for Antigravity & Claude
var ag = JarvisCoreLogic.BuildLocalWakeSpec("antigravity", "conv-12345", "Собери клиент", "proj-1", "Тест");
Assert(ag.Transport == "antigravity_http" && ag.JsonBody.Contains("conversation://conv-12345"), "antigravity payload");

var cl = JarvisCoreLogic.BuildLocalWakeSpec("claude", "uuid-9999", "Исправь тест");
Assert(cl.Transport == "subprocess_argv" && cl.Argv[1] == "--resume" && cl.Argv[2] == "uuid-9999", "claude argv");

// 5. Single-key trigger validation (Scroll Lock / Pause / F9 allowed, plain letter 'A' without modifier rejected)
Assert(JarvisCoreLogic.ValidateCustomHotkey(0, 0x91).Ok, "Scroll Lock valid as single key");
Assert(JarvisCoreLogic.ValidateCustomHotkey(0, 0x13).Ok, "Pause/Break valid as single key");
Assert(JarvisCoreLogic.ValidateCustomHotkey(0, 0x78).Ok, "F9 valid as single key");
Assert(!JarvisCoreLogic.ValidateCustomHotkey(0, 0x41).Ok, "Plain 'A' without modifier rejected");
Assert(JarvisCoreLogic.ValidateCustomHotkey(0x0001, 0x4A).Ok, "Alt+J valid with modifier");

// 6. WAV container + trailing C2PA metadata chunk stripped cleanly on client side too
byte[] fakePcm = [0x10, 0x00, 0x20, 0x00, 0x30, 0x00, 0x40, 0x00];
using var ms = new MemoryStream();
using (var bw = new BinaryWriter(ms))
{
    bw.Write("RIFF"u8);
    bw.Write(36 + fakePcm.Length + 16);
    bw.Write("WAVE"u8);
    bw.Write("fmt "u8);
    bw.Write(16);
    bw.Write((short)1); bw.Write((short)1); bw.Write(24000); bw.Write(48000); bw.Write((short)2); bw.Write((short)16);
    bw.Write("data"u8);
    bw.Write(fakePcm.Length);
    bw.Write(fakePcm);
    bw.Write("C2PA"u8);
    bw.Write(8);
    bw.Write([0xFF, 0x7F, 0x00, 0x80, 0xFF, 0x7F, 0x00, 0x80]);
}
byte[] stripped = JarvisCoreLogic.TrimToEvenPcmBytes(ms.ToArray());
Assert(stripped.Length == fakePcm.Length, "RIFF header and C2PA static tail stripped to pure PCM");

Console.WriteLine("AlfaJarvis.Tests: ALL 7 TEST SUITES PASSED");

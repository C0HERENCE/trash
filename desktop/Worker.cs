using System.Diagnostics;
using System.IO;
using System.Text;
using System.Text.Json;
using System.Windows.Automation.Peers;
using System.Windows.Controls;
using System.Windows.Media.Imaging;
using static Highlights.App;

namespace Highlights;

public sealed class CampAccount
{
    public string Key { get; set; } = "";
    public string Name { get; set; } = "";
    public string Nickname { get; set; } = "";
    public string LoginType { get; set; } = "";
    public string[] Roles { get; set; } = [];
    public bool Valid { get; set; }
    public bool Selected { get; set; }
    public string Provider => LoginType == "qq" ? "QQ" : L("微信", "WeChat");
    public string Initial => string.IsNullOrWhiteSpace(Nickname) ? Name[..1] :
        System.Globalization.StringInfo.GetNextTextElement(Nickname);
    public string Title => string.IsNullOrWhiteSpace(Nickname) || Nickname == Name ? Name : Nickname + "  ·  " + Name;
    public string Detail => !Valid ? L("需重新登录", "Sign in again") :
        Roles.Length > 0 ? string.Join("  /  ", Roles) : L("登录信息已保存", "Sign-in saved locally");
}

public sealed class ClipFolder
{
    public string Path { get; set; } = "";
    public string Name { get; set; } = "";
    public string Date { get; set; } = "";
    public string Sample { get; set; } = "";
    public string Movie { get; set; } = "";
    public bool Local { get; set; }
    public bool Imported { get; set; }
    public bool HasMovie => !string.IsNullOrEmpty(Movie);
    public long Size { get; set; }
    public int Count { get; set; }
    public bool Selected { get; set; }
    public string CountText => L($"{Count} 段", Count == 1 ? "1 clip" : $"{Count} clips");
    public string SizeText => Bytes(Size);
    public static string Bytes(long n) => n >= 1_000_000_000 ? $"{n / 1e9:0.00} GB" : $"{n / 1e6:0.#} MB";
    public string TimeText => Date.Replace("  ", "   ");
    public string Label => $"{TimeText}  {Name}  {CountText}  {SizeText}" + (HasMovie ? L("  已有成片", "  Merged") : "");
    public override string ToString() => Label;
}

// Announce a row as one named action, without re-reading each label and the thumbnail.
public sealed class ClipButton : Button
{
    protected override AutomationPeer OnCreateAutomationPeer() => new RowPeer(this);
    private sealed class RowPeer(ClipButton owner) : ButtonAutomationPeer(owner)
    {
        protected override List<AutomationPeer>? GetChildrenCore() => null;
    }
}

public sealed class ClipCheckBox : CheckBox
{
    protected override AutomationPeer OnCreateAutomationPeer() => new RowPeer(this);
    private sealed class RowPeer(ClipCheckBox owner) : CheckBoxAutomationPeer(owner)
    {
        protected override List<AutomationPeer>? GetChildrenCore() => null;
    }
}

public sealed class Snapshot
{
    public Dictionary<string, string> UploadForm { get; set; } = new();
    public Preferences Preferences { get; set; } = new();
    public string? Mode { get; set; }
    public bool Bili { get; set; }
    public bool Media { get; set; }
    public List<CampAccount> Accounts { get; set; } = [];
    public List<ClipFolder> Folders { get; set; } = [];
}

public sealed class Preferences
{
    public Dictionary<string, string> Upload { get; set; } = new();
    public string DownloadWorkers { get; set; } = "4";
    public string BattleWorkers { get; set; } = "2";
    public string UploadWorkers { get; set; } = "0";
    public string ProbeWorkers { get; set; } = "4";
    public string ClockWorkers { get; set; } = "2";
    public string RepairWorkers { get; set; } = "2";
    public string LocalWorkers { get; set; } = "2";
    public string EncodeWorkers { get; set; } = "1";
    public string MergeWorkers { get; set; } = "1";
    public string HumanBefore { get; set; } = "12";
    public string HumanAfter { get; set; } = "5";
    public string BotBefore { get; set; } = "5";
    public string BotAfter { get; set; } = "2";
    public string ReplayRoot { get; set; } = "";
    public string LocalRoot { get; set; } = "";
    public string TemplatePath { get; set; } = "";
    public string Title { get; set; } = "";
}

public sealed record Moment(string At, string[] Tags);
public sealed record ClipInfo(int Number, string Path, string Name, string Clock, string Duration,
                              string Target, string Start, string Details, Moment[] Moments)
{
    public string Index => Number.ToString("00");
    public string Kind => Target switch
    {
        "human" => L("真人", "Human"), "bot" => L("人机", "Bot"),
        "mixed" => L("真人 + 人机", "Human + bot"), "action" => L("其他事件", "Action"),
        _ => L("未知", "Unknown")
    };
    public string Time => L($"成片 {Start}", $"Merged {Start}");
    public string Tip => Name + (Details.Length > 0 ? L("\n片内时间\n", "\nIn clip\n") + Details : "");
    public string Label => $"{Index}  {Kind}  {Time}  " + string.Join(", ", Moments.SelectMany(m => m.Tags));
}

public sealed record ClipCatalog(List<ClipInfo> Clips, string Description, int Missing, int Highlights, int Events);

public sealed class ReplayItem
{
    public string Key { get; set; } = "";
    public long Start { get; set; }
    public long End { get; set; }
    public bool Selected { get; set; }
    public bool HasClips { get; set; }
    public bool HasMovie { get; set; }
    public string ExportState => HasMovie ? L("已有成片", "Merged") : HasClips ? L("已有片段", "Clips saved") : L("未找到导出", "No export found");
    public string Date => DateTimeOffset.FromUnixTimeSeconds(Start).LocalDateTime.ToString("yyyy-MM-dd   HH:mm");
    public string Length => End > Start ? TimeSpan.FromSeconds(End - Start).ToString(@"hh\:mm\:ss") : "—";
}

public sealed record MatchRow(string Date, string Role, string Mode, string Map, int Kills);

/// <summary>Each job has its own worker and pipe. Never pass user data on a command line.</summary>
public sealed class Worker
{
    public static readonly JsonSerializerOptions Json = new() { PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower };
    private Process? current;
    private bool stopping;
    public event Action<JsonElement>? Update;

    public async Task<JsonElement> RunAsync(object request)
    {
        var python = Path.Combine(Root, "venv", "Scripts", "python.exe");
        if (!File.Exists(python) || !File.Exists(Path.Combine(Root, "desktop_worker.py")))
            throw new InvalidOperationException(L("请将程序放在项目根目录，并检查 venv 和 desktop_worker.py。",
                                                  "Keep the EXE beside desktop_worker.py and the project's venv."));
        var start = new ProcessStartInfo(python)
        {
            WorkingDirectory = Root, UseShellExecute = false, CreateNoWindow = true,
            RedirectStandardInput = true, RedirectStandardOutput = true, RedirectStandardError = true,
            StandardInputEncoding = new UTF8Encoding(false), StandardOutputEncoding = Encoding.UTF8,
            StandardErrorEncoding = Encoding.UTF8
        };
        start.Environment["G4P_MENU_LANGUAGE"] = English ? "en" : "zh";
        start.Environment["G4P_DESKTOP_PIPE"] = "1";
        foreach (var value in new[] { "-X", "utf8", "-u", "desktop_worker.py" }) start.ArgumentList.Add(value);
        using var proc = new Process { StartInfo = start };
        proc.Start();
        current = proc;
        try
        {
            var errorReader = proc.StandardError.ReadToEndAsync();
            await proc.StandardInput.WriteLineAsync(JsonSerializer.Serialize(request, Json));
            JsonElement result = default;
            string? error = null;
            while (await proc.StandardOutput.ReadLineAsync() is { } line)
            {
                if (stopping || line.Length == 0) continue;
                using var document = JsonDocument.Parse(line);
                var msg = document.RootElement;
                switch (msg.GetProperty("event").GetString())
                {
                    case "result": result = msg.GetProperty("data").Clone(); break;
                    case "error": error = msg.GetProperty("text").GetString(); break;
                    case "cancelled": stopping = true; break;
                    default: Update?.Invoke(msg); break;
                }
            }
            await proc.WaitForExitAsync();
            await errorReader; // Drain library diagnostics without exposing login material.
            if (stopping) throw new OperationCanceledException();
            if (error != null || proc.ExitCode != 0 || result.ValueKind == JsonValueKind.Undefined)
                throw new InvalidOperationException(error ?? L("任务意外退出，请检查项目环境。", "The worker exited. Check your project environment."));
            return result;
        }
        catch (Exception) when (stopping) { throw new OperationCanceledException(); }
        finally
        {
            current = null;
            if (!proc.HasExited) proc.Kill(entireProcessTree: true);
        }
    }

    public void Answer(object data) => current?.StandardInput.WriteLine(JsonSerializer.Serialize(data, Json));

    public async void Cancel(bool graceful = false)
    {
        stopping = true;
        var proc = current;
        if (proc == null) return;
        try
        {
            if (graceful)
            {
                proc.StandardInput.Close();
                await Task.Delay(1200);
            }
            if (current == proc && !proc.HasExited) proc.Kill(entireProcessTree: true);
        }
        catch (InvalidOperationException) { }
        catch (System.ComponentModel.Win32Exception) { }
        catch (IOException) { }
    }
}

/// <summary>Extract just one small preview frame at a time, only for visible rows.</summary>
internal static class Thumbnails
{
    private static readonly SemaphoreSlim Gate = new(1);
    private static readonly Dictionary<string, BitmapImage> Cache = new();
    public static BitmapImage Decode(byte[] bytes)
    {
        using var stream = new MemoryStream(bytes);
        var image = new BitmapImage();
        image.BeginInit();
        image.CacheOption = BitmapCacheOption.OnLoad;
        image.StreamSource = stream;
        image.EndInit();
        image.Freeze();
        return image;
    }
    public static async Task<BitmapImage?> ReadAsync(string path, Func<bool> wanted)
    {
        if (string.IsNullOrEmpty(path) || !File.Exists(path)) return null;
        var key = path + File.GetLastWriteTimeUtc(path).Ticks;
        await Gate.WaitAsync();
        try
        {
            if (!wanted()) return null;
            if (Cache.TryGetValue(key, out var cached)) return cached;
            var start = new ProcessStartInfo(Path.Combine(Root, "bin", "ffmpeg.exe"))
            {
                UseShellExecute = false, CreateNoWindow = true, RedirectStandardOutput = true,
                RedirectStandardError = true
            };
            foreach (var arg in new[] { "-nostdin", "-loglevel", "error", "-threads", "1", "-filter_threads", "1",
                "-skip_frame", "nokey", "-i", path, "-an", "-frames:v", "1", "-vf", "scale=480:-2",
                "-c:v", "mjpeg", "-q:v", "4", "-threads", "1", "-f", "image2pipe", "pipe:1" })
                start.ArgumentList.Add(arg);
            using var proc = Process.Start(start)!;
            using var buffer = new MemoryStream();
            using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(7));
            try
            {
                var err = proc.StandardError.ReadToEndAsync(timeout.Token);
                await proc.StandardOutput.BaseStream.CopyToAsync(buffer, timeout.Token);
                await proc.WaitForExitAsync(timeout.Token);
                await err;
            }
            finally { if (!proc.HasExited) proc.Kill(); }
            if (proc.ExitCode != 0 || buffer.Length == 0) return null;
            if (Cache.Count >= 48) Cache.Remove(Cache.Keys.First());
            return Cache[key] = Decode(buffer.ToArray());
        }
        catch (Exception) { return null; } // The folder is still usable without a thumbnail.
        finally { Gate.Release(); }
    }
}

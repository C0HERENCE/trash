using System.ComponentModel;
using System.Diagnostics;
using System.IO;
using System.Text.Json;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using Microsoft.Win32;
using Microsoft.VisualBasic.FileIO;
using static Highlights.App;
using Path = System.IO.Path;

namespace Highlights;

public partial class MainWindow : Window
{
    private Snapshot state = new();
    private List<ReplayItem> picks = [];
    private readonly List<string> log = [];
    private readonly List<string> outputs = [];
    private Worker? active;
    private Dialog? logWindow;
    private bool busy, canCancel, closing, closeAfterStop;
    private string? source, uploadFile;
    private string page = "replay";
    private string[] SelectedKeys => state.Accounts.Where(a => a.Selected).Select(a => a.Key).ToArray();
    private List<ClipFolder> SelectedFolders => state.Folders.Where(f => f.Selected).ToList();
    private static Visibility ShowIf(bool visible) => visible ? Visibility.Visible : Visibility.Collapsed;

    public MainWindow()
    {
        InitializeComponent();
        Width = Math.Min(Width, SystemParameters.WorkArea.Width - 24);
        Height = Math.Min(Height, SystemParameters.WorkArea.Height - 24);
    }

    private async void WindowLoaded(object sender, RoutedEventArgs e)
    {
        NavigateTo(page);
        if (picks.Count > 0) ShowPickedReplays();
        else CountChanged(Count, null!);
        await Refresh();
    }

    private void Navigate(object sender, RoutedEventArgs e) => NavigateTo(((RadioButton)sender).Name switch
    {
        "NavAccounts" => "accounts", "NavMerge" => "merge", "NavLocal" => "local",
        "NavUpload" => "upload", "NavSettings" => "settings", _ => "replay"
    });

    private void NavigateTo(string name)
    {
        page = name;
        NavReplay.IsChecked = name == "replay";
        NavMerge.IsChecked = name is "merge" or "clips";
        NavLocal.IsChecked = name == "local";
        NavUpload.IsChecked = name == "upload";
        NavAccounts.IsChecked = name == "accounts";
        NavSettings.IsChecked = name == "settings";
        PageTitle.Text = name switch
        {
            "merge" => L("片段合并", "Merge clips"), "local" => L("本地录像", "Recordings"),
            "accounts" => L("账号管理", "Accounts"), "upload" => L("视频投稿", "Upload to Bilibili"),
            "clips" => L("片段明细", "Clip details"), "settings" => L("设置", "Settings"),
            _ => L("回放剪辑", "Live replays")
        };
        EditPage.Visibility = ShowIf(name is "replay" or "local");
        ReplayPage.Visibility = ShowIf(name == "replay");
        LocalPage.Visibility = ShowIf(name == "local");
        MergePage.Visibility = ShowIf(name == "merge");
        SettingsPage.Visibility = ShowIf(name == "settings");
        ClipPage.Visibility = ShowIf(name == "clips");
        AccountsPage.Visibility = ShowIf(name == "accounts");
        UploadPage.Visibility = ShowIf(name == "upload");
        CampButton.Visibility = ShowIf(name is "replay" or "local");
        BiliButton.Visibility = ShowIf(name is "replay" or "upload");
        if (name == "merge") UpdateSelection();
        if (name == "settings") LoadPreferences();
        else returnPage = null;
        UpdateEdit();
    }

    private async Task Refresh(bool announce = true)
    {
        if (announce) SetBusy(true);
        try
        {
            var snapshot = await new Worker().RunAsync(new { op = "state" });
            var selected = SelectedFolders.Select(f => f.Path).ToHashSet(StringComparer.OrdinalIgnoreCase);
            var external = state.Folders.Where(f => f.Imported).ToList();
            state = snapshot.Deserialize<Snapshot>(Worker.Json)!;
            foreach (var f in external.Where(x => Directory.Exists(x.Path)))
            {
                if (state.Folders.Any(s => s.Path == f.Path)) continue;
                var updated = outputs.LastOrDefault(p => File.Exists(p) && SameParent(p, f.Path));
                if (updated != null) f.Movie = updated;
                state.Folders.Add(f);
            }
            foreach (var folder in state.Folders) folder.Selected = selected.Contains(folder.Path);
            var recent = state.Folders.Where(f => !f.Local && f.Count > 0).Take(6).ToList();
            Recent.ItemsSource = recent;
            RecentEmpty.Text = L("完成首次下载后，片段会显示在这里。", "Your downloads will appear here.");
            RecentEmpty.Visibility = ShowIf(recent.Count == 0);
            FolderList.ItemsSource = state.Folders;
            FoldersEmpty.Visibility = ShowIf(state.Folders.Count == 0);
            AccountList.ItemsSource = state.Accounts;
            if (page == "settings") LoadPreferences();
            AccountsEmpty.Visibility = ShowIf(state.Accounts.Count == 0);
            Human.IsChecked = state.Mode == "human";
            All.IsChecked = state.Mode == "all";
            Super.IsChecked = state.Mode == "super";
            UpdateAccounts();
            UpdateEdit();
            if (page == "merge") UpdateSelection();
            if (announce) SetBusy(false);
            if (!state.Media) Report(L("找不到 bin 中的 FFmpeg 或 FFprobe。", "FFmpeg or FFprobe is missing from bin."), true);
            else if (state.Mode == null) Report(L("剪辑模式无效，请重新选择。", "Select a valid clip mode."), true);
            else if (announce) Report(L("就绪", "Ready"));
        }
        catch (Exception ex)
        {
            if (announce) SetBusy(false);
            RecentEmpty.Text = L("未能读取项目。请检查任务日志。", "Could not read this project. See the task log.");
            Report(ex.Message, true);
        }
    }

    private void UpdateAccounts()
    {
        var selected = state.Accounts.Where(a => a.Selected).ToList();
        var text = selected.Count switch
        {
            0 => L("选择营地账号", "Choose account"),
            1 => selected[0].Name.Length > 12 ? selected[0].Name[..11] + "…" : selected[0].Name,
            _ => L($"营地账号  ·  {selected.Count}", $"Camp accounts  ·  {selected.Count}")
        };
        CampButton.Content = text;
        CampButton.ToolTip = selected.Count == 0 ? text : string.Join("\n", selected.Select(a => a.Title));
        SelectionSummary.Text = L($"已选 {selected.Count} 个", $"{selected.Count} selected");
        BiliButton.Content = state.Bili ? L("B 站  ·  已配置", "Bilibili  ·  Saved") : L("登录 B 站", "Sign in to Bilibili");
        BiliDetail.Text = state.Bili
            ? L("已保存登录信息。下载和投稿时会检查有效性。", "Saved sign-in. Verified when downloading or uploading.")
            : L("扫码后可获取直播回放并投稿。", "Sign in to download replays and submit videos.");
    }

    private void Report(string text, bool error = false)
    {
        Status.Text = text.Replace('\n', ' ').Replace('\r', ' ');
        Status.ToolTip = text;
        StatusDot.Fill = (Brush)FindResource(error ? "Danger" : busy ? "Accent" : "Success");
        if (error) Append(text);
    }

    private void Append(string text)
    {
        var line = $"{DateTime.Now:HH:mm:ss}   {text}";
        log.Add(line);
        if (log.Count > 1200) log.RemoveRange(0, 200);
        if (logWindow is { IsVisible: true })
        {
            logWindow.Log.AppendText("\n" + line);
            logWindow.Log.ScrollToEnd();
        }
    }

    private void OnUpdate(JsonElement msg)
    {
        switch (msg.GetProperty("event").GetString())
        {
            case "output":
                var file = msg.GetProperty("path").GetString()!;
                outputs.Add(file);
                Append(L("输出文件  ", "Saved  ") + file);
                OutputButton.Visibility = Visibility.Visible;
                break;
            case "log":
                var line = msg.GetProperty("text").GetString()!;
                Append(line);
                if (line.StartsWith("[同步]") || line.StartsWith("[Sync]") || line.StartsWith("[提示]") || line.StartsWith("[INFO]"))
                    Report(line[(line.IndexOf(']') + 1)..].Trim());
                break;
            case "progress":
                Report(msg.GetProperty("text").GetString()!);
                if (msg.TryGetProperty("total", out var total))
                {
                    Progress.IsIndeterminate = false;
                    Progress.Maximum = total.GetInt32();
                    Progress.Value = msg.GetProperty("current").GetInt32();
                }
                else Progress.IsIndeterminate = SystemParameters.ClientAreaAnimation;
                break;
            case "calibration":
                var prompt = new Dialog(this, L("手动校准", "Manual calibration"), ok: L("继续剪辑", "Continue"));
                prompt.AsCalibration(msg);
                if (prompt.ShowDialog() == true) active?.Answer(prompt.CalibrationResult!);
                else active?.Cancel();
                break;
        }
    }

    private void SetBusy(bool working, bool cancel = false)
    {
        busy = working;
        canCancel = cancel;
        Navigation.IsEnabled = Workspace.IsEnabled = !working;
        CancelTask.Visibility = ShowIf(working && cancel);
        Progress.Visibility = ShowIf(working);
        Progress.IsIndeterminate = working && SystemParameters.ClientAreaAnimation;
        Progress.Value = 0;
    }

    private async Task<JsonElement?> Run(object request, string message, bool cancel = false, bool createsOutput = false)
    {
        if (busy) return null;
        active = new Worker();
        active.Update += OnUpdate;
        SetBusy(true, cancel);
        if (createsOutput)
        {
            outputs.Clear();
            OutputButton.Visibility = Visibility.Collapsed;
        }
        var clock = Stopwatch.StartNew();
        Append(message);
        Report(message);
        try
        {
            var result = await active.RunAsync(request);
            if (createsOutput) await Refresh(false);
            SetBusy(false);
            var completion = L("已完成", "Completed");
            if (createsOutput)
            {
                if (outputs.Count > 0 && File.Exists(outputs[^1])) completion += "  ·  " + Path.GetFileName(outputs[^1]) + "  ·  " + ClipFolder.Bytes(new FileInfo(outputs[^1]).Length);
                completion += L($"  ·  耗时 {clock.Elapsed.TotalSeconds:0.0} 秒", $"  ·  {clock.Elapsed.TotalSeconds:0.0} s");
            }
            Report(completion);
            Append(completion);
            return result;
        }
        catch (OperationCanceledException)
        {
            SetBusy(false);
            Report(L("任务已停止", "Task stopped"));
            Append(Status.Text);
        }
        catch (Exception ex) { Report(ex.Message, true); }
        finally
        {
            SetBusy(false);
            active = null;
            if (closeAfterStop) _ = Dispatcher.BeginInvoke(Close);
        }
        return null;
    }

    private bool Confirm(string title, string details, string ok) =>
        new Dialog(this, title, details, ok).ShowDialog() == true;

    private async void ModeChanged(object sender, RoutedEventArgs e)
    {
        var mode = sender == Human ? "human" : sender == All ? "all" : "super";
        if (state.Mode == mode) return;
        var result = await Run(new { op = "mode", mode }, L("保存剪辑模式", "Saving clip mode"));
        if (result != null) { state.Mode = mode; Report(L("剪辑模式已保存", "Clip mode saved")); }
        else await Refresh(false);
    }

    private void UpdateEdit()
    {
        var local = page == "local";
        MergeAfter.Visibility = Shutdown.Visibility = ShowIf(!local);
        var merge = local || MergeAfter.IsChecked == true;
        var upload = UploadAfter.IsChecked == true;
        Shutdown.IsEnabled = !local && upload;
        if (!Shutdown.IsEnabled) Shutdown.IsChecked = false;
        var customRoot = local ? state.Preferences.LocalRoot : state.Preferences.ReplayRoot;
        EditHint.Text = customRoot.Length > 0 ? L("保存至  ", "Save to  ") + customRoot
            : local ? L("成片保存在原始录像旁的独立目录。", "Output is saved beside your recording.")
            : merge ? L("同步拼接，只修复必要的切点画面。", "Sync merge repairs frames at cuts.")
                    : L("仅下载片段和时间对照表。", "Save clips and a timeline only.");
        EditHint.TextTrimming = TextTrimming.CharacterEllipsis;
        EditHint.TextWrapping = TextWrapping.NoWrap;
        EditHint.ToolTip = EditHint.Text;
        StartEdit.Content = local
            ? upload ? L("剪辑并投稿", "Edit and upload") : L("开始剪辑", "Start editing")
            : upload ? L("下载、合并并投稿", "Download, merge & upload")
            : merge ? L("下载并合并", "Download and merge") : L("下载片段", "Download clips");
        StartEdit.IsEnabled = !local || source != null;
    }

    private void OptionsChanged(object sender, RoutedEventArgs e)
    {
        if (sender == MergeAfter && MergeAfter.IsChecked != true) UploadAfter.IsChecked = false;
        if (UploadAfter.IsChecked == true) MergeAfter.IsChecked = true;
        UpdateEdit();
    }

    private void ChangeCount(object sender, RoutedEventArgs e)
    {
        int.TryParse(Count.Text, out var n);
        Count.Text = Math.Clamp(n + (sender == Increase ? 1 : -1), 1, 20).ToString();
    }

    private void CountChanged(object sender, TextChangedEventArgs e)
    {
        if (CountHint == null) return;
        bool ok = int.TryParse(Count.Text, out var n) && n is >= 1 and <= 20;
        CountHint.Text = ok ? L("按开播时间从早到晚处理，每场单独导出。", "Each replay is exported separately, oldest first.")
            : L("请输入 1 到 20 之间的场数。", "Enter a number between 1 and 20.");
        CountHint.Foreground = (Brush)FindResource(ok ? "Muted" : "Danger");
        Decrease.IsEnabled = !ok || n > 1;
        Increase.IsEnabled = !ok || n < 20;
    }

    private async void ReplaysClick(object sender, RoutedEventArgs e)
    {
        var data = await Run(new { op = "replays" }, L("正在获取 B 站直播回放…", "Loading Bilibili replays…"), true);
        if (data == null) return;
        var items = data.Value.GetProperty("replays").Deserialize<List<ReplayItem>>(Worker.Json)!;
        if (items.Count == 0) { Report(L("没有可用的直播回放。", "No replays are available."), true); return; }
        foreach (var item in items) item.Selected = picks.Any(p => p.Key == item.Key);
        var dialog = new Dialog(this, L("多选直播回放", "Pick replays"),
            L("按开播时间勾选，每场单独导出。状态按当前保存目录统计，包含其他剪辑模式，已有片段可能不完整。",
              "Select streams by start time. Local status includes other modes and partial exports in the current folder."));
        dialog.AsReplayPicker(items);
        if (dialog.ShowDialog() != true) return;
        picks = items.Where(r => r.Selected).OrderBy(r => r.Start).ToList();
        ShowPickedReplays();
    }

    private void ShowPickedReplays()
    {
        RecentCount.Visibility = Visibility.Collapsed;
        PickedReplays.Visibility = Visibility.Visible;
        ChooseReplays.Content = L("修改选择", "Edit selection");
        PickedCount.Text = L($"已选 {picks.Count} 场", $"{picks.Count} selected");
        CountHint.Text = string.Join("  /  ", picks.Take(3).Select(r =>
            DateTimeOffset.FromUnixTimeSeconds(r.Start).LocalDateTime.ToString("MM-dd HH:mm")))
            + (picks.Count > 3 ? "  …" : "");
        CountHint.ToolTip = string.Join("\n", picks.Select(r => r.Date));
        CountHint.Foreground = (Brush)FindResource("Muted");
    }

    private void UseRecent(object sender, RoutedEventArgs e)
    {
        picks.Clear();
        ChooseReplays.Content = L("多选回放", "Pick replays");
        RecentCount.Visibility = Visibility.Visible;
        PickedReplays.Visibility = Visibility.Collapsed;
        CountHint.ToolTip = null;
        CountChanged(Count, null!);
    }

    private async void StartEditClick(object sender, RoutedEventArgs e)
    {
        bool local = page == "local";
        if (state.Mode == null) { Report(L("请先选择剪辑模式。", "Select a clip mode."), true); return; }
        if (SelectedKeys.Length == 0)
        {
            NavigateTo("accounts");
            Report(L("请选择至少一个营地账号。", "Select a Camp account first."), true);
            return;
        }
        int.TryParse(Count.Text, out var n);
        if (!local && picks.Count == 0 && (n < 1 || n > 20)) { Count.Focus(); return; }
        var upload = UploadAfter.IsChecked == true;
        var shutdown = !local && upload && Shutdown.IsChecked == true;
        string scope = local ? Path.GetFileName(source)! : picks.Count == 0
            ? L($"最近 {n} 场回放", $"Latest {n} replays") : L($"所选 {picks.Count} 场回放", $"{picks.Count} selected replays");
        if (upload && !ConfirmUpload(scope, shutdown)) return;
        object req = local
            ? new { op = "local", path = source, mode = state.Mode, manual = Manual.IsChecked == true, upload, accounts = SelectedKeys }
            : new { op = "replay", keys = picks.Count == 0 ? null : picks.Select(p => p.Key).ToArray(),
                count = picks.Count == 0 ? (int?)n : null, merge = MergeAfter.IsChecked == true,
                mode = state.Mode, upload, accounts = SelectedKeys };
        var result = await Run(req, L($"匹配营地战绩  ·  {scope}", $"Matching battles  ·  {scope}"), !upload, true);
        Shutdown.IsChecked = false;
        UploadAfter.IsChecked = false;
        UpdateEdit();
        if (shutdown && result.HasValue && result.Value.GetProperty("completed").GetInt32() > 0)
            await ScheduleShutdown();
    }

    private bool ConfirmUpload(string scope, bool shutdown) => Confirm(L("确认投稿到 B 站", "Submit to Bilibili"),
        scope + "\n\n" + L("将使用当前 B 站账号提交视频。", "Uses the signed-in Bilibili account.")
        + "\n" + L("模板  ", "Template  ") + TemplateName
        + "\n" + L("标题  ", "Title  ") + (state.Preferences.Title.Length > 0 ? state.Preferences.Title : L("默认", "Default"))
        + (shutdown ? "\n\n" + L("全部成功后 3 分钟关机，请先保存其他工作。", "The PC will shut down three minutes after success. Save other work first.") : ""),
        L("确认投稿", "Submit"));

    private async Task ScheduleShutdown()
    {
        try
        {
            using var p = Process.Start(new ProcessStartInfo(Path.Combine(Environment.SystemDirectory, "shutdown.exe"), "/s /t 180")
                { UseShellExecute = false, CreateNoWindow = true })!;
            await p.WaitForExitAsync();
            if (p.ExitCode != 0) throw new InvalidOperationException();
            Report(L("将在 3 分钟后关机。可使用 shutdown /a 取消。", "Shutdown in three minutes. Run shutdown /a to cancel."));
        }
        catch { Report(L("未能安排关机。", "Could not schedule shutdown."), true); }
    }

    private void RecentClick(object sender, RoutedEventArgs e)
    {
        var chosen = (ClipFolder)((Button)sender).DataContext;
        foreach (var f in state.Folders) f.Selected = f == chosen;
        FolderList.Items.Refresh();
        NavigateTo("merge");
        FolderList.ScrollIntoView(chosen);
    }

    private void AllClipsClick(object sender, RoutedEventArgs e) => NavigateTo("merge");
    private void AccountsClick(object sender, RoutedEventArgs e) => NavigateTo("accounts");
    private void ManageBili(object sender, RoutedEventArgs e)
    {
        if (state.Bili) NavigateTo("accounts");
        else SignIn(bili: true);
    }

    private void UpdateSelection()
    {
        var selected = SelectedFolders;
        string sample = selected.FirstOrDefault()?.Sample ?? "";
        MergeImage.Tag = sample;
        _ = Preview(MergeImage);
        var size = ClipFolder.Bytes(selected.Sum(f => f.Size));
        var count = selected.Sum(f => f.Count);
        MergeInfo.Text = selected.Count == 0 ? L("请在左侧勾选目录", "Select a folder on the left") :
            L($"{selected.Count} 组  ·  {count} 段  ·  {size}",
              $"{selected.Count} {(selected.Count == 1 ? "folder" : "folders")}  ·  {count} {(count == 1 ? "clip" : "clips")}  ·  {size}");
        StartMerge.IsEnabled = count > 0 && selected.All(f => f.Count > 0);
        OpenSelected.IsEnabled = selected.Count != 0;
        Cleanup.IsEnabled = selected.Count > 0 && selected.All(f => !f.Local && IsReplayFolder(f.Path));
        MethodChanged(SyncMethod, null!);
    }

    private void MethodChanged(object sender, RoutedEventArgs e) => MergeHint.Text = SyncMethod.IsChecked == true
        ? L("保留原画，只用 CPU 修复必要的切点，音频逐段对齐。", "Copy video, repair cut frames on CPU and align audio for each clip.")
        : L("重新编码所有画面，会占用更多 GPU 或 CPU，文件可能明显增大。", "Re-encode the entire video. Higher GPU or CPU usage and possibly larger files.");

    private void FolderChanged(object sender, RoutedEventArgs e) => UpdateSelection();

    private void ClearFolders(object sender, RoutedEventArgs e)
    {
        foreach (var f in state.Folders) f.Selected = false;
        FolderList.Items.Refresh();
        UpdateSelection();
    }

    private async void ChooseFolder(object sender, RoutedEventArgs e)
    {
        var dialog = new OpenFolderDialog { Multiselect = true, Title = L("选择片段目录", "Choose clip folders") };
        if (dialog.ShowDialog(this) == true) await AddFolders(dialog.FolderNames);
    }

    private async Task AddFolders(string[] paths)
    {
        foreach (var path in paths)
        {
            try
            {
                var info = await new Worker().RunAsync(new { op = "folder", path });
                var folder = info.Deserialize<ClipFolder>(Worker.Json)!;
                folder.Imported = true;
                state.Folders.RemoveAll(f => string.Equals(f.Path, folder.Path, StringComparison.OrdinalIgnoreCase));
                folder.Selected = true;
                state.Folders.Insert(0, folder);
                Report(L("已选择目录  ", "Selected  ") + folder.Name);
            }
            catch (Exception ex) { Report(ex.Message, true); }
        }
        FolderList.Items.Refresh();
        FoldersEmpty.Visibility = ShowIf(state.Folders.Count == 0);
        if (state.Folders.Count > 0) FolderList.ScrollIntoView(state.Folders[0]);
        UpdateSelection();
    }

    private async void FolderDropped(object sender, DragEventArgs e)
    {
        if (e.Data.GetData(DataFormats.FileDrop) is string[] paths)
            await AddFolders(paths.Select(p => File.Exists(p) ? Path.GetDirectoryName(p)! : p).Distinct().ToArray());
    }

    private async void StartMergeClick(object sender, RoutedEventArgs e)
    {
        bool full = FullMethod.IsChecked == true;
        if (full && !Confirm(L("完整重编码", "Full re-encode"), MergeHint.Text, L("继续", "Continue"))) return;
        await Run(new { op = "merge", paths = SelectedFolders.Select(f => f.Path).ToArray(), strategy = full ? "reencode" : "sync" },
                  L("正在读取片段时间戳…", "Inspecting timestamps…"), true, true);
    }

    private static bool SameParent(string path, string parent) =>
        string.Equals(Path.GetDirectoryName(path), parent, StringComparison.OrdinalIgnoreCase);

    private bool IsReplayFolder(string path) => (SameParent(path, Path.Combine(Root, "clips")) ||
        (SameParent(path, ReplayDirectory) && File.Exists(Path.Combine(path, "replay_clips.json")))) &&
        Directory.Exists(path) && !File.Exists(Path.Combine(path, "local_plan.json")) &&
        !File.Exists(Path.Combine(path, "camp_events.json")) && !File.Exists(Path.Combine(path, "submit_pending.json")) &&
        !File.Exists(Path.Combine(path, "bilibili_receipt.json")) &&
        !File.GetAttributes(path).HasFlag(FileAttributes.ReparsePoint);

    private async void CleanupClick(object sender, RoutedEventArgs e)
    {
        var folders = SelectedFolders;
        if (!folders.All(f => IsReplayFolder(f.Path))) return;
        try
        {
            var files = folders.SelectMany(f => Directory.EnumerateFiles(f.Path))
                .Where(p => System.Text.RegularExpressions.Regex.IsMatch(Path.GetFileName(p),
                    @"^(clips_all(_\d+)?\.mp4|_ffmpeg_concat_list[^\\]*\.txt)$")).ToList();
            var dirs = folders.SelectMany(f => new[] { Path.Combine(f.Path, "_fixed"), Path.Combine(f.Path, "_norm") })
                .Where(Directory.Exists).ToList();
            if (files.Count + dirs.Count == 0) { Report(L("没有可清理的合并产物。", "No merge output to clean.")); return; }
            if (!Confirm(L("移到回收站", "Move to Recycle Bin"),
                L("只处理下列合并产物，保留所有原始片段。\n\n", "Keep original clips and recycle these outputs:\n\n") +
                string.Join("\n", files.Concat(dirs).Select(p => Path.GetRelativePath(Root, p))), L("移到回收站", "Recycle"))) return;
            foreach (var path in files.Concat(dirs))
            {
                if (File.GetAttributes(path).HasFlag(FileAttributes.ReparsePoint)) throw new IOException();
                if (Directory.Exists(path)) FileSystem.DeleteDirectory(path, UIOption.OnlyErrorDialogs, RecycleOption.SendToRecycleBin, UICancelOption.ThrowException);
                else FileSystem.DeleteFile(path, UIOption.OnlyErrorDialogs, RecycleOption.SendToRecycleBin, UICancelOption.ThrowException);
            }
            await Refresh(false);
            Report(L("合并产物已移到回收站。", "Moved outputs to the Recycle Bin."));
        }
        catch (Exception) { Report(L("未能移到回收站，已停止清理。", "Could not recycle an item. Cleanup stopped."), true); }
    }

    private void ChooseLocal(object sender, RoutedEventArgs e)
    {
        var dialog = new OpenFileDialog { Filter = L("游戏录像", "Recordings") + "|*.mp4;*.mkv;*.flv;*.mov;*.ts;*.m4v" };
        if (dialog.ShowDialog(this) == true) SetSource(dialog.FileName, false);
    }

    private void ChooseUpload(object sender, RoutedEventArgs e)
    {
        var dialog = new OpenFileDialog { Filter = "MP4|*.mp4" };
        if (dialog.ShowDialog(this) == true) SetSource(dialog.FileName, true);
    }

    private void SourceDropped(object sender, DragEventArgs e) => Dropped(e, false);
    private void UploadDropped(object sender, DragEventArgs e) => Dropped(e, true);

    private void Dropped(DragEventArgs e, bool upload)
    {
        if (e.Data.GetData(DataFormats.FileDrop) is string[] { Length: 1 } files) SetSource(files[0], upload);
        else Report(L("请一次选择一份视频。", "Choose one video at a time."), true);
    }

    private void SetSource(string path, bool upload)
    {
        var suffix = Path.GetExtension(path).ToLowerInvariant();
        if (!File.Exists(path) || (upload ? suffix != ".mp4" : suffix is not (".mp4" or ".mov" or ".mkv" or ".ts" or ".flv" or ".m4v")))
        {
            Report(L("文件类型不支持。", "Unsupported video file."), true);
            return;
        }
        var image = upload ? UploadImage : LocalImage;
        image.Tag = path;
        _ = Preview(image);
        (upload ? UploadEmpty : LocalEmpty).Visibility = Visibility.Collapsed;
        var label = upload ? UploadName : LocalName;
        label.Text = Path.GetFileName(path) + "    ·    " + ClipFolder.Bytes(new FileInfo(path).Length);
        label.ToolTip = path;
        if (upload) { uploadFile = path; StartUpload.IsEnabled = true; }
        else { source = path; UpdateEdit(); }
    }

    private async void UploadClick(object sender, RoutedEventArgs e)
    {
        if (uploadFile == null) return;
        var result = await Run(new { op = "upload_preview", path = uploadFile }, L("正在读取投稿信息…", "Preparing upload preview…"));
        if (result == null) return;
        var preview = result.Value;
        var title = preview.GetProperty("title").GetString();
        var intro = preview.GetProperty("description").GetString();
        var details = L($"投稿标题  {title}\n模板  {TemplateName}", $"Title  {title}\nTemplate  {TemplateName}");
        var kind = preview.GetProperty("original").GetBoolean() ? L("自制", "Original") : L("转载", "Repost");
        var schedule = preview.GetProperty("schedule").GetString();
        if (string.IsNullOrEmpty(schedule)) schedule = L("立即投稿", "Submit now");
        details += $"\n{kind}    ·    {L("分区", "Category")} {preview.GetProperty("tid")}    ·    {schedule}"
                 + $"\n{L("标签", "Tags")}  {preview.GetProperty("tags")}"
                 + $"\n{L("封面", "Cover")}  {Path.GetFileName(preview.GetProperty("cover").GetString())}";
        var dialog = new Dialog(this, L("确认投稿到 B 站", "Review upload"), details, L("确认投稿", "Submit"));
        if (!string.IsNullOrWhiteSpace(intro)) dialog.AsDescription(intro);
        if (dialog.ShowDialog() != true) return;
        await Run(new { op = "upload", path = uploadFile, preview, start = preview.GetProperty("start") },
                  L("正在投稿…", "Submitting to Bilibili…"));
    }

    private void AddAccount(object sender, RoutedEventArgs e) => SignIn();
    private void BiliClick(object sender, RoutedEventArgs e) => SignIn(bili: true);
    private void Relogin(object sender, RoutedEventArgs e) => SignIn((CampAccount)((Button)sender).DataContext);

    private async void SignIn(CampAccount? account = null, bool bili = false)
    {
        string title = bili ? L("登录 B 站", "Sign in to Bilibili") : account == null ?
            L("添加营地账号", "Add Camp account") : L("重新扫码", "Sign in again");
        var dialog = new Dialog(this, title, ok: L("获取二维码", "Get QR code"));
        dialog.AsLogin(account, bili);
        if (dialog.ShowDialog() == true)
        {
            await Refresh(false);
            Report(bili || account != null ? L("登录已更新", "Sign-in updated") :
                L("账号已添加。点击「只用这个」可切换账号。", "Account added. Select Use only to switch."));
        }
    }

    private async void DeleteAccount(object sender, RoutedEventArgs e)
    {
        var row = (CampAccount)((Button)sender).DataContext;
        if (busy || !state.Accounts.Contains(row) ||
            !Confirm(L("删除本地营地账号？", "Delete local Camp account?"),
                $"{row.Title} ({row.Provider})\n{row.Key}\n\n" +
                L("将永久删除本地登录文件，不可撤销。游戏账号和视频会保留。",
                  "Permanently delete the local sign-in file? Your game account and videos will be kept."),
                L("确认删除", "Delete"))) return;
        var result = await Run(new { op = "delete_account", key = row.Key }, L("正在删除账号…", "Deleting account…"));
        await Refresh(false);
        if (result != null) Report(L($"已删除本地账号「{row.Name}」。", $"Deleted local account {row.Name}."));
    }

    private async void CheckAccount(object sender, RoutedEventArgs e)
    {
        var row = (CampAccount)((Button)sender).DataContext;
        var result = await Run(new { op = "check", key = row.Key }, L("正在向营地查询游戏角色…", "Checking Camp roles…"), true);
        if (result == null) return;
        row.Roles = result.Value.Deserialize<CampAccount>(Worker.Json)!.Roles;
        AccountList.Items.Refresh();
        Report(L($"营地已确认 {row.Roles.Length} 个角色。", $"Camp confirmed {row.Roles.Length} role(s)."));
    }

    private async void AccountChanged(object sender, RoutedEventArgs e) => await SaveSelection(SelectedKeys);
    private async void SelectOnly(object sender, RoutedEventArgs e) => await SaveSelection([((CampAccount)((Button)sender).DataContext).Key]);

    private async Task SaveSelection(string[] keys)
    {
        if (await Run(new { op = "select", keys }, L("保存账号选择", "Saving account selection")) == null)
        {
            await Refresh(false);
            return;
        }
        foreach (var account in state.Accounts) account.Selected = keys.Contains(account.Key);
        AccountList.Items.Refresh();
        UpdateAccounts();
        Report(L("已保存。回放剪辑和本地录像将使用选中的营地账号。", "Both workflows will use the selected Camp accounts."));
    }

    private async void SettingsClick(object sender, RoutedEventArgs e)
    {
        var result = await Run(new { op = "settings" }, L("正在编辑「超级精彩击杀」规则…", "Editing epic shots filters…"));
        if (result == null) return;
        var old = English;
        ReadLanguage();
        if (English != old) { Reload(); return; }
        Report(result.Value.GetProperty("saved").GetBoolean() ? L("已保存筛选条件。", "Filters saved.") : L("未修改筛选条件。", "Filters unchanged."));
    }

    private void Reload()
    {
        var fresh = new MainWindow { page = page, state = state, picks = picks, Width = Width, Height = Height, Left = Left, Top = Top,
            WindowStartupLocation = WindowStartupLocation.Manual, WindowState = WindowState };
        fresh.Count.Text = Count.Text;
        fresh.MergeAfter.IsChecked = MergeAfter.IsChecked;
        fresh.UploadAfter.IsChecked = UploadAfter.IsChecked;
        fresh.Shutdown.IsChecked = Shutdown.IsChecked;
        fresh.Manual.IsChecked = Manual.IsChecked;
        fresh.FullMethod.IsChecked = FullMethod.IsChecked;
        fresh.log.AddRange(log);
        fresh.outputs.AddRange(outputs);
        fresh.OutputButton.Visibility = OutputButton.Visibility;
        Application.Current.MainWindow = fresh;
        fresh.Show();
        if (source != null) fresh.SetSource(source, false);
        if (uploadFile != null) fresh.SetSource(uploadFile, true);
        Close();
    }

    private async void RefreshClick(object sender, RoutedEventArgs e) => await Refresh();

    private void LogClick(object sender, RoutedEventArgs e)
    {
        logWindow = new Dialog(this, L("任务日志", "Task log"), ok: L("关闭", "Close"));
        logWindow.AsLog(log.Count == 0 ? L("本次启动还没有任务。", "No tasks yet.") : string.Join("\n", log));
        logWindow.ShowDialog();
        logWindow = null;
    }

    private async Task Preview(Image image)
    {
        image.Source = null;
        if (image.Tag is not string path || !image.IsVisible) return;
        bool Wanted() => !closing && image.IsVisible && image.Tag as string == path;
        var value = await Thumbnails.ReadAsync(path, Wanted);
        if (Wanted()) image.Source = value;
    }

    private async void LoadPreview(object sender, RoutedEventArgs e) => await Preview((Image)sender);
    private async void PreviewVisible(object sender, DependencyPropertyChangedEventArgs e)
    {
        if ((bool)e.NewValue) await Preview((Image)sender);
    }
    private async void PreviewContext(object sender, DependencyPropertyChangedEventArgs e)
    {
        await System.Windows.Threading.Dispatcher.Yield();
        if (sender is Image { IsLoaded: true } image) await Preview(image);
    }

    private void ClipsClick(object sender, RoutedEventArgs e)
    {
        var path = page switch
        {
            "clips" when browsing != null => browsing.Path,
            "local" when state.Preferences.LocalRoot.Length > 0 => state.Preferences.LocalRoot,
            "local" when source != null => Path.GetDirectoryName(source)!,
            _ => ReplayDirectory
        };
        try { Directory.CreateDirectory(path); OpenFolder(path); }
        catch (Exception ex) { Report(ex.Message, true); }
    }

    private void OpenFolder(string path)
    {
        try
        {
            if (!Directory.Exists(path)) throw new DirectoryNotFoundException(path);
            Process.Start(new ProcessStartInfo(path) { UseShellExecute = true });
        }
        catch (Exception ex) { Report(ex.Message, true); }
    }

    private void OpenSelectedClick(object sender, RoutedEventArgs e)
    {
        if (SelectedFolders.Count > 0) OpenFolder(SelectedFolders[0].Path);
    }
    private void OpenOutput(object sender, RoutedEventArgs e)
    {
        if (outputs.Count > 0) OpenFolder(Directory.Exists(outputs[^1]) ? outputs[^1] : Path.GetDirectoryName(outputs[^1])!);
    }

    private void StopClick(object sender, RoutedEventArgs e)
    {
        var job = active;
        if (canCancel && Confirm(L("停止当前任务？", "Stop this task?"),
            L("已完成的片段和成片会保留。", "Completed clips and videos will be kept."), L("停止", "Stop")))
            job?.Cancel(graceful: true);
    }

    private void WindowClosing(object? sender, CancelEventArgs e)
    {
        if (busy)
        {
            e.Cancel = true;
            if (closeAfterStop) return;
            if (!canCancel)
            {
                Report(L("请等待当前任务完成后再关闭。", "Wait for this operation to finish before closing."), true);
                return;
            }
            if (!Confirm(L("任务正在进行", "Task in progress"), L("停止任务并关闭窗口？", "Stop the task and close?"), L("停止并关闭", "Stop and close")))
                return;
            if (busy)
            {
                closeAfterStop = true;
                active?.Cancel(graceful: true);
                return;
            }
            e.Cancel = false;
        }
        closing = true;
    }

    private void WindowStateChanged(object? sender, EventArgs e)
    {
        if (Frame == null) return;
        bool max = WindowState == WindowState.Maximized;
        Frame.Margin = new Thickness(max ? 8 : 0);
        MaximizeButton.Tag = FindResource(max ? "Restore" : "Maximize");
    }

    private void MinimizeClick(object sender, RoutedEventArgs e) => SystemCommands.MinimizeWindow(this);
    private void MaximizeClick(object sender, RoutedEventArgs e)
    {
        if (WindowState == WindowState.Maximized) SystemCommands.RestoreWindow(this);
        else SystemCommands.MaximizeWindow(this);
    }
    private void CloseClick(object sender, RoutedEventArgs e) => Close();
}

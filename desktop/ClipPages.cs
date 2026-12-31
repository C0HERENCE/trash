using System.IO;
using System.Diagnostics;
using System.Text.Json;
using System.Windows;
using System.Windows.Controls;
using Microsoft.Win32;
using static Highlights.App;

namespace Highlights;

public partial class MainWindow
{
    private string? returnPage;
    private ClipFolder? browsing;
    private ClipCatalog? catalog;
    private string ReplayDirectory => state.Preferences.ReplayRoot.Length > 0
        ? state.Preferences.ReplayRoot : Path.Combine(Root, "clips");
    private string TemplateName => state.Preferences.TemplatePath.Length > 0
        ? Path.GetFileName(state.Preferences.TemplatePath) : "upload_template.json";

    private void SetWorkerCounts(Preferences prefs)
    {
        DownloadWorkers.Text = prefs.DownloadWorkers;
        BattleWorkers.Text = prefs.BattleWorkers;
        UploadWorkers.Text = prefs.UploadWorkers;
        ProbeWorkers.Text = prefs.ProbeWorkers;
        ClockWorkers.Text = prefs.ClockWorkers;
        RepairWorkers.Text = prefs.RepairWorkers;
        LocalWorkers.Text = prefs.LocalWorkers;
        EncodeWorkers.Text = prefs.EncodeWorkers;
        MergeWorkers.Text = prefs.MergeWorkers;
    }

    private void ResetWorkers(object sender, RoutedEventArgs e) => SetWorkerCounts(new Preferences());

    private void SerialWorkers(object sender, RoutedEventArgs e)
    {
        foreach (var input in WorkerGrid.Children.OfType<StackPanel>().SelectMany(p => p.Children.OfType<TextBox>()))
            input.Text = "1";
    }

    private void LoadPreferences()
    {
        UseChinese.IsChecked = !English;
        UseEnglish.IsChecked = English;
        ReplayPlaceholder.Text = L("默认 · ", "Default · ") + Path.Combine(Root, "clips");
        SetWorkerCounts(state.Preferences);
        HumanBefore.Text = state.Preferences.HumanBefore;
        HumanAfter.Text = state.Preferences.HumanAfter;
        BotBefore.Text = state.Preferences.BotBefore;
        BotAfter.Text = state.Preferences.BotAfter;
        ReplayRoot.Text = state.Preferences.ReplayRoot;
        LocalRoot.Text = state.Preferences.LocalRoot;
        TemplatePath.Text = state.Preferences.TemplatePath;
        UploadTitle.Text = state.Preferences.Title;
        LoadUploadForm(state.UploadForm);
        TitleChanged(UploadTitle, null!);
    }

    private void OutputSettingsClick(object sender, RoutedEventArgs e)
    {
        returnPage = page;
        NavigateTo("settings");
        SettingsTabs.SelectedItem = GeneralTab;
    }

    private void TimingClick(object sender, RoutedEventArgs e)
    {
        OutputSettingsClick(sender, e);
        SettingsTabs.SelectedItem = TimingTab;
        TimingScroll.ScrollToTop();
        HumanBefore.Focus();
        HumanBefore.SelectAll();
    }

    private void ResetTiming(object sender, RoutedEventArgs e)
    {
        HumanBefore.Text = "12";
        HumanAfter.Text = "5";
        BotBefore.Text = "5";
        BotAfter.Text = "2";
    }

    private void TitleChanged(object sender, TextChangedEventArgs e)
    {
        if (TitlePreview == null) return;
        var now = DateTime.Now;
        var example = UploadTitle.Text.Trim().Replace("{date}", now.ToString("yyyy-MM-dd"))
            .Replace("{time}", now.ToString("HH:mm"));
        if (example.Length == 0) example = $"回放 {now:yyyy年MM月dd日}";
        TitlePreview.Text = L("可用 {date} 和 {time}    预览  ", "Use {date} and {time}    Preview  ") + example;
        TitlePreview.ToolTip = TitlePreview.Text;
    }

    private string? PickOutput(string initial)
    {
        var picker = new OpenFolderDialog { Title = L("选择保存目录", "Choose output folder") };
        if (Directory.Exists(initial)) picker.InitialDirectory = initial;
        return picker.ShowDialog(this) == true ? picker.FolderName : null;
    }

    private void ChooseRoot(object sender, RoutedEventArgs e)
    {
        var input = (TextBox)((Button)sender).CommandParameter;
        if (PickOutput(input.Text) is { } path) input.Text = path;
    }

    private void SharedFolderClick(object sender, RoutedEventArgs e)
    {
        if (PickOutput(ReplayRoot.Text) is { } path) ReplayRoot.Text = LocalRoot.Text = path;
    }

    private void ResetPath(object sender, RoutedEventArgs e) => ((TextBox)((Button)sender).CommandParameter).Clear();

    private async void ChooseTemplate(object sender, RoutedEventArgs e)
    {
        var picker = new OpenFileDialog { Filter = "JSON (*.json)|*.json", InitialDirectory = Path.Combine(Root, "bilibili"),
            Title = L("选择投稿模板", "Choose upload template") };
        if (picker.ShowDialog(this) == true) await ChangeTemplate(picker.FileName);
    }

    private void CancelPreferences(object sender, RoutedEventArgs e)
    {
        if (returnPage != null) NavigateTo(returnPage);
        else LoadPreferences();
    }

    private async void SavePreferences(object sender, RoutedEventArgs e)
    {
        if (!uploadFormReady)
        {
            Report(L("请选择有效的投稿模板或恢复默认。", "Choose a valid template or reset it."), true);
            return;
        }
        var preferences = new Preferences { ReplayRoot = ReplayRoot.Text, LocalRoot = LocalRoot.Text,
            DownloadWorkers = DownloadWorkers.Text,
            BattleWorkers = BattleWorkers.Text,
            UploadWorkers = UploadWorkers.Text,
            ProbeWorkers = ProbeWorkers.Text,
            ClockWorkers = ClockWorkers.Text,
            RepairWorkers = RepairWorkers.Text,
            LocalWorkers = LocalWorkers.Text,
            EncodeWorkers = EncodeWorkers.Text,
            MergeWorkers = MergeWorkers.Text,
            HumanBefore = HumanBefore.Text, HumanAfter = HumanAfter.Text,
            BotBefore = BotBefore.Text, BotAfter = BotAfter.Text,
            TemplatePath = TemplatePath.Text, Title = UploadTitle.Text, Upload = ReadUploadForm() };
        var language = UseEnglish.IsChecked == true ? "en" : "zh";
        var result = await Run(new { op = "preferences", preferences, language }, L("正在保存设置…", "Saving settings…"));
        if (result == null) return;
        state.Preferences = result.Value.Deserialize<Preferences>(Worker.Json)!;
        if (returnPage != null) NavigateTo(returnPage);
        if (English != (language == "en"))
        {
            ReadLanguage();
            Reload();
            return;
        }
        await Refresh(false);
        Report(L("已保存设置", "Settings saved"));
    }

    private async void BrowseClips(object sender, RoutedEventArgs e)
    {
        var folder = (ClipFolder)((Button)sender).DataContext;
        var result = await Run(new { op = "clips", path = folder.Path }, L("正在读取片段标签…", "Reading clip tags…"));
        if (result == null) return;
        browsing = folder;
        HighlightsOnly.IsChecked = false;
        NavigateTo("clips");
        DisplayClips(result.Value);
    }

    private void DisplayClips(JsonElement data)
    {
        catalog = data.Deserialize<ClipCatalog>(Worker.Json)!;
        ClipHeading.Text = browsing!.TimeText;
        ClipHeading.ToolTip = browsing.Path;
        PlayMovie.Visibility = ShowIf(browsing.HasMovie);
        Backfill.Visibility = ShowIf(catalog.Missing > 0);
        Backfill.ToolTip = L($"有 {catalog.Missing} 段可尝试补全，原视频保持不变。",
                             $"Try to match {catalog.Missing} clips. Videos stay unchanged.");
        ShowIntro.IsEnabled = catalog.Description.Length > 0;
        HighlightsOnly.IsEnabled = catalog.Highlights != 0;
        if (!HighlightsOnly.IsEnabled) HighlightsOnly.IsChecked = false;
        var n = catalog.Clips.Count;
        var summary = new List<string> { L($"{n} 段", $"{n} clips") };
        foreach (var group in catalog.Clips.GroupBy(c => c.Target).OrderByDescending(g => g.Count()))
        {
            var label = group.Key == "mixed" ? L("混合", "Mixed") : group.First().Kind;
            summary.Add($"{label} {group.Count()}");
        }
        summary.Add(L($"精彩 {catalog.Highlights} 段", $"{catalog.Highlights} highlights"));
        ClipSummary.Text = string.Join("   ·   ", summary);
        ClipSummary.ToolTip = ClipSummary.Text;
        ClipEmpty.Visibility = ShowIf(n == 0);
        FilterClips(HighlightsOnly, null!);
        Report(L($"共 {catalog.Events} 个精彩事件，点击缩略图播放片段。",
                 $"{catalog.Events} highlight events. Click a thumbnail to play."));
    }

    private void FilterClips(object sender, RoutedEventArgs e)
    {
        if (catalog == null) return;
        Clips.ItemsSource = HighlightsOnly.IsChecked == true
            ? catalog.Clips.Where(c => c.Moments.Length > 0).ToList() : catalog.Clips;
        if (Clips.Items.Count > 0) Clips.ScrollIntoView(Clips.Items[0]);
    }

    private void BackToFolders(object sender, RoutedEventArgs e)
    {
        NavigateTo("merge");
        if (browsing != null) FolderList.ScrollIntoView(browsing);
    }

    private async void BackfillClick(object sender, RoutedEventArgs e)
    {
        if (browsing == null) return;
        if (SelectedKeys.Length == 0)
        {
            Report(L("请先在账号管理中选择营地账号。", "Select a Camp account first."), true);
            return;
        }
        var data = await Run(new { op = "backfill", path = browsing.Path, accounts = SelectedKeys },
            L("正在从营地补全片段信息…", "Looking up Camp matches…"), true);
        if (data != null) DisplayClips(data.Value);
    }

    private void ShowIntroClick(object sender, RoutedEventArgs e)
    {
        if (catalog == null) return;
        var preview = new Dialog(this, L("视频简介", "Video description"),
            L("时间点按完整合并顺序计算，勾选「仅看精彩」不会改变时间。", "Times refer to the full merge, even when filtered."),
            L("复制简介", "Copy description"));
        preview.AsDescription(catalog.Description);
        if (preview.ShowDialog() != true) return;
        try
        {
            Clipboard.SetText(catalog.Description);
            Report(L("简介已复制", "Description copied"));
        }
        catch (Exception ex) { Report(ex.Message, true); }
    }

    private void OpenClipFolder(object sender, RoutedEventArgs e) => OpenFolder(browsing!.Path);

    private void PlayMovieClick(object sender, RoutedEventArgs e) => PlayVideo(browsing!.Movie);

    private void PlayClip(object sender, RoutedEventArgs e) => PlayVideo(((ClipInfo)((Button)sender).DataContext).Path);

    private void PlayVideo(string path)
    {
        try
        {
            if (browsing == null || !SameParent(path, browsing.Path) || !File.Exists(path) ||
                !string.Equals(Path.GetExtension(path), ".mp4", StringComparison.OrdinalIgnoreCase) ||
                File.GetAttributes(path).HasFlag(FileAttributes.ReparsePoint))
                throw new IOException(L("文件不可用，请重新打开片段目录。", "Video unavailable. Reopen the clip folder."));
            Process.Start(new ProcessStartInfo(path) { UseShellExecute = true });
            Report(L("播放  ", "Playing  ") + Path.GetFileName(path));
        }
        catch (Exception ex) { Report(ex.Message, true); }
    }
}

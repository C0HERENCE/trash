using System.IO;
using System.Text.Json;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media.Imaging;
using Microsoft.Win32;
using static Highlights.App;

namespace Highlights;

public partial class MainWindow
{
    private string coverPath = "";
    private bool uploadFormReady;

    private void UploadSettingsClick(object sender, RoutedEventArgs e)
    {
        OutputSettingsClick(sender, e);
        SettingsTabs.SelectedItem = UploadTab;
        UploadScroll.ScrollToTop();
    }

    private Dictionary<string, TextBox> UploadInputs() => new()
    {
        ["tid"] = CategoryId, ["tags"] = UploadTags, ["description"] = UploadIntro,
        ["source"] = UploadSource, ["dynamic"] = UploadDynamic, ["schedule"] = PublishAt,
        ["collection_mid"] = UploadMid, ["collection_season_id"] = SeasonId,
        ["collection_section_id"] = SectionId, ["collection_title"] = SectionName
    };

    private Dictionary<string, CheckBox> UploadOptions() => new()
    {
        ["no_reprint"] = NoReprint, ["recreate"] = Recreate, ["watermark"] = Watermark,
        ["up_close_reply"] = CloseComments, ["up_selection_reply"] = FeaturedComments,
        ["up_close_danmu"] = CloseDanmu, ["open_elec"] = OpenElec, ["lossless_music"] = Lossless,
        ["dolby"] = Dolby, ["section_enabled"] = UseSection
    };

    private void LoadUploadForm(Dictionary<string, string> form)
    {
        uploadFormReady = form.Count > 0;
        foreach (var (key, input) in UploadInputs()) input.Text = form.GetValueOrDefault(key, "");
        foreach (var (key, option) in UploadOptions()) option.IsChecked = form.GetValueOrDefault(key) == "1";
        OriginalVideo.IsChecked = form.GetValueOrDefault("original") != "0";
        RepostedVideo.IsChecked = OriginalVideo.IsChecked != true;
        ShowCover(form.GetValueOrDefault("cover_path", ""));
        if (!uploadFormReady) Report(L("无法读取投稿模板，请重新选择或恢复默认。", "Select a valid upload template or reset it."), true);
    }

    private Dictionary<string, string> ReadUploadForm()
    {
        var form = UploadInputs().ToDictionary(p => p.Key, p => p.Value.Text.Trim().Replace("\r\n", "\n"));
        foreach (var (key, option) in UploadOptions()) form[key] = option.IsChecked == true ? "1" : "0";
        form["original"] = OriginalVideo.IsChecked == true ? "1" : "0";
        form["cover_path"] = coverPath;
        return form;
    }

    private async Task<bool> ChangeTemplate(string path)
    {
        var result = await Run(new { op = "upload_form", path }, L("读取投稿模板…", "Loading template…"));
        if (result == null) return false;
        TemplatePath.Text = path;
        LoadUploadForm(result.Value.Deserialize<Dictionary<string, string>>(Worker.Json)!);
        Report(L("已载入模板，保存设置后生效。", "Template loaded. Save settings to apply."));
        return true;
    }

    private async void DefaultTemplate(object sender, RoutedEventArgs e) => await ChangeTemplate("");
    private async void RestoreUpload(object sender, RoutedEventArgs e)
    {
        if (await ChangeTemplate(TemplatePath.Text)) UploadTitle.Clear();
    }

    private void SetCategory(object sender, RoutedEventArgs e) =>
        CategoryId.Text = (string)((Button)sender).CommandParameter;

    private void CommentOptionChanged(object sender, RoutedEventArgs e)
    {
        if (sender == CloseComments && CloseComments.IsChecked == true) FeaturedComments.IsChecked = false;
        if (sender == FeaturedComments && FeaturedComments.IsChecked == true) CloseComments.IsChecked = false;
    }

    private void ChooseCover(object sender, RoutedEventArgs e)
    {
        var picker = new OpenFileDialog { Filter = "PNG / JPEG|*.png;*.jpg;*.jpeg", Title = L("选择投稿封面", "Choose cover") };
        if (picker.ShowDialog(this) == true && !ShowCover(picker.FileName, true))
            Report(L("无法读取图片，请选择有效的 PNG 或 JPEG 文件。", "Choose a valid PNG or JPEG image."), true);
    }

    private bool ShowCover(string path, bool requireImage = false)
    {
        BitmapImage? image = null;
        try
        {
            if (path.Length > 0)
            {
                using var stream = File.OpenRead(Path.GetFullPath(path, Root));
                image = new BitmapImage();
                image.BeginInit();
                image.CacheOption = BitmapCacheOption.OnLoad;
                image.DecodePixelWidth = 320;
                image.StreamSource = stream;
                image.EndInit();
                image.Freeze();
            }
        }
        catch (Exception)
        {
            if (requireImage) return false;
            image = null;
        }
        coverPath = path;
        CoverImage.Source = image;
        CoverEmpty.Visibility = ShowIf(image == null);
        CoverEmpty.Text = path.Length == 0 ? L("未选择封面", "No cover") : L("封面不可用", "Unavailable");
        CoverFile.Text = Path.GetFileName(path);
        CoverFile.ToolTip = path;
        return image != null;
    }

    private void TagsChanged(object sender, TextChangedEventArgs e)
    {
        if (TagChips == null) return;
        TagChips.Children.Clear();
        var tags = UploadTags.Text.Split(new[] { ',', '，' }, StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries)
            .Distinct().ToArray();
        foreach (var tag in tags)
        {
            var chip = new Button { Content = tag + "  ×", Margin = new Thickness(0, 2, 6, 0),
                Padding = new Thickness(9, 0, 9, 0), MinHeight = 26, Height = 26,
                ToolTip = L("移除标签", "Remove tag") };
            chip.Click += (_, _) => UploadTags.Text = string.Join(", ", tags.Where(t => t != tag));
            TagChips.Children.Add(chip);
        }
    }
}

using System.ComponentModel;
using System.Globalization;
using System.Text.Json;
using System.Windows;
using System.Windows.Controls;
using static Highlights.App;

namespace Highlights;

public partial class Dialog : Window
{
    private Worker? login;
    private string? replacement;
    private bool bili;
    private bool closed;
    private double duration;
    public object? CalibrationResult { get; private set; }
    public List<ReplayItem> Picks { get; private set; } = [];

    public Dialog(Window owner, string title, string description = "", string? ok = null)
    {
        InitializeComponent();
        Owner = owner;
        Title = title;
        MaxHeight = Math.Min(710, SystemParameters.WorkArea.Height - 32);
        Description.Text = description;
        if (ok != null) Accept.Content = ok;
    }

    public void AsLogin(CampAccount? account, bool bilibili)
    {
        SignIn.Visibility = Visibility.Visible;
        bili = bilibili;
        replacement = account?.Key;
        CampForm.Visibility = account != null || bili ? Visibility.Collapsed : Visibility.Visible;
        if (account != null)
        {
            AccountName.Text = account.Name;
            QQ.IsChecked = account.LoginType == "qq";
            Description.Text = L($"请用原账号的{account.Provider}扫码。验证身份和角色后更新「{account.Name}」。",
                                  $"Use the original {account.Provider} account to refresh {account.Name}.");
        }
        if (bili) Description.Text = L("请用哔哩哔哩客户端扫码。确认成功后将更新项目的 B 站登录。", "Scan with Bilibili to update this project's sign-in.");
        Loaded += async (_, _) =>
        {
            if (account == null && !bili) AccountName.Focus();
            else await RequestCode();
        };
    }

    public void AsReplayPicker(List<ReplayItem> items)
    {
        Width = Math.Min(620, Owner.ActualWidth - 48);
        Picks = items;
        Replays.ItemsSource = items;
        ReplayTools.Visibility = Replays.Visibility = Visibility.Visible;
        UpdateReplaySelection();
    }

    private void ChooseReplayBatch(object sender, RoutedEventArgs e)
    {
        var action = (string)((Button)sender).CommandParameter;
        foreach (var row in Picks)
            row.Selected = action == "all" || (action == "missing" && !row.HasClips && !row.HasMovie);
        Replays.Items.Refresh();
        UpdateReplaySelection();
    }

    private void ReplaySelectionChanged(object sender, RoutedEventArgs e)
    {
        // Wait until WPF has written the checkbox state back to the item.
        Dispatcher.InvokeAsync(UpdateReplaySelection, System.Windows.Threading.DispatcherPriority.DataBind);
    }

    private void UpdateReplaySelection()
    {
        int count = Picks.Count(p => p.Selected);
        ReplaySummary.Text = L($"已选 {count} / {Picks.Count} 场", $"{count} of {Picks.Count} selected");
        if (count > 1)
        {
            int gaps = Picks.FindLastIndex(p => p.Selected) - Picks.FindIndex(p => p.Selected) + 1 - count;
            if (gaps > 0) ReplaySummary.Text += L($"  ·  中间有 {gaps} 场未选", $"  ·  {gaps} skipped in between");
        }
        Accept.IsEnabled = count > 0;
        Accept.Content = L($"确认选择 ({count})", $"Select ({count})");
    }

    public void AsCalibration(JsonElement data)
    {
        Width = 548;
        Calibration.Visibility = Visibility.Visible;
        duration = data.GetProperty("duration").GetDouble();
        Description.Text = L($"录像时长 {duration:0.###} 秒。选择首次淘汰所在的对局，计数含人机，不含击倒。",
            $"Recording length {duration:0.###} seconds. Select the first match. Count bots but exclude knockdowns.");
        Matches.ItemsSource = data.GetProperty("matches").Deserialize<List<MatchRow>>(Worker.Json);
        Matches.SelectedIndex = 0;
    }

    public void AsLog(string text)
    {
        Width = Math.Min(736, Owner.ActualWidth - 80);
        Log.Text = text;
        Log.Visibility = Visibility.Visible;
        Log.ScrollToEnd();
        CancelButton.Visibility = Visibility.Collapsed;
    }

    public void AsDescription(string text)
    {
        Width = Math.Min(680, Owner.ActualWidth - 80);
        Log.Text = text;
        Log.FontFamily = (System.Windows.Media.FontFamily)FindResource("Font");
        Log.FontSize = 14;
        Log.Padding = new Thickness(12, 8, 12, 8);
        Log.Margin = new Thickness(0, 10, 0, 0);
        Log.Visibility = Visibility.Visible;
        System.Windows.Automation.AutomationProperties.SetName(Log, L("视频简介", "Description"));
    }

    private void ShowProblem(string message, Control? field = null)
    {
        Problem.Text = message;
        Problem.Visibility = Visibility.Visible;
        field?.Focus();
    }

    private async void AcceptClick(object sender, RoutedEventArgs e)
    {
        Problem.Visibility = Visibility.Collapsed;
        if (SignIn.IsVisible)
        {
            await RequestCode();
            return;
        }
        if (Replays.IsVisible && !Picks.Any(r => r.Selected))
        {
            ShowProblem(L("至少选择一场回放。", "Select at least one replay."));
            return;
        }
        if (Calibration.IsVisible)
        {
            if (Matches.SelectedItem is not MatchRow row)
            {
                ShowProblem(L("请选择对局。", "Select a match."), Matches);
                return;
            }
            if (!double.TryParse(Seconds.Text, NumberStyles.AllowDecimalPoint, CultureInfo.InvariantCulture, out var seconds)
                || !double.IsFinite(seconds) || seconds < 0 || seconds >= duration)
            {
                ShowProblem(L($"请输入 0 到 {duration:0.###} 之间的秒数，例如 7.316。", $"Enter seconds between 0 and {duration:0.###}, such as 7.316."), Seconds);
                return;
            }
            if (!int.TryParse(KillNumber.Text, out int number) || number < 1 || number > row.Kills)
            {
                ShowProblem(L($"请输入 1 至 {row.Kills} 的淘汰序号。", $"Enter an elimination number from 1 to {row.Kills}."), KillNumber);
                return;
            }
            CalibrationResult = new { index = Matches.SelectedIndex, seconds, number };
        }
        DialogResult = true;
    }

    private async Task RequestCode()
    {
        if (login != null) return;
        if (!bili && string.IsNullOrWhiteSpace(AccountName.Text))
        {
            ShowProblem(L("请填写账号备注。", "Enter an account label."), AccountName);
            return;
        }
        string method = bili ? "bili" : QQ.IsChecked == true ? "qq" : "wx";
        string app = bili ? L("哔哩哔哩", "Bilibili") : method == "qq" ? "QQ" : L("微信", "WeChat");
        Accept.IsEnabled = false;
        CampForm.IsEnabled = false;
        ScanState.Text = L("正在获取二维码…", "Requesting QR code…");
        Accept.Content = L("等待扫码", "Waiting");
        login = new Worker();
        login.Update += data =>
        {
            if (closed) return;
            var type = data.GetProperty("event").GetString();
            if (type == "qr")
            {
                Qr.Source = Thumbnails.Decode(data.GetProperty("image").GetBytesFromBase64());
                QrFrame.Visibility = Visibility.Visible;
                ScanState.Text = L($"请用{app}扫码登录", $"Scan with {app}");
            }
            if (type == "status")
                ScanState.Text = data.GetProperty("status").GetString() switch
                {
                    "scanned" => L("已扫码，请在手机上确认。", "Confirm on your phone."),
                    "confirming" => L("正在校验登录信息…", "Verifying sign-in…"),
                    _ => L($"请用{app}扫码登录", $"Scan with {app}")
                };
        };
        try
        {
            await login.RunAsync(new { op = "login", name = AccountName.Text.Trim(), method, replace = replacement });
            login = null;
            if (!closed) DialogResult = true;
        }
        catch (OperationCanceledException) { }
        catch (Exception ex)
        {
            if (closed) return;
            Qr.Source = null;
            QrFrame.Visibility = Visibility.Collapsed;
            ScanState.Text = "";
            Accept.Content = L("重新获取", "Try again");
            Accept.IsEnabled = CampForm.IsEnabled = true;
            ShowProblem(ex.Message, CampForm.IsVisible ? AccountName : Accept);
        }
        finally { login = null; }
    }

    private void CloseClick(object sender, RoutedEventArgs e) => Close();

    private void DialogClosing(object? sender, CancelEventArgs e)
    {
        closed = true;
        Qr.Source = null;
        login?.Cancel(graceful: true);
    }
}

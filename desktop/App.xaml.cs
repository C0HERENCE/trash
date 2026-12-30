using System.IO;
using System.Windows;
using System.Windows.Markup;

namespace Highlights;

public partial class App : Application
{
    public static readonly string Root = AppContext.BaseDirectory;
    public static bool English { get; private set; }

    public static string L(string zh, string en) => English ? en : zh;

    public static void ReadLanguage()
    {
        var path = Path.Combine(Root, "epic_shots_language.txt");
        try { English = File.Exists(path) && File.ReadAllText(path).Trim() == "en"; }
        catch (IOException) { English = false; }
        catch (UnauthorizedAccessException) { English = false; }
    }

    protected override void OnStartup(StartupEventArgs e)
    {
        // No video is rendered in this process. Keep desktop controls off the capture GPU.
        System.Windows.Media.RenderOptions.ProcessRenderMode = System.Windows.Interop.RenderMode.SoftwareOnly;
        Directory.SetCurrentDirectory(Root);
        ReadLanguage();
        base.OnStartup(e);
    }
}

// Both languages live with the corresponding control. A switch reloads the window.
public sealed class TExtension(string zh, string en) : MarkupExtension
{
    public override object ProvideValue(IServiceProvider serviceProvider) => App.L(zh, en);
}

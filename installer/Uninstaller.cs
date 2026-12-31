using System;
using System.IO;
using System.Windows.Forms;

[assembly: System.Reflection.AssemblyTitle("DictaScript VoiceAssistant Uninstaller")]
[assembly: System.Reflection.AssemblyProduct("DictaScript VoiceAssistant")]
[assembly: System.Reflection.AssemblyCompany("DictaScript Contributors")]
[assembly: System.Reflection.AssemblyVersion(DictaScriptInstaller.BuildVersion.AssemblyVersion)]
[assembly: System.Reflection.AssemblyFileVersion(DictaScriptInstaller.BuildVersion.AssemblyVersion)]
[assembly: System.Reflection.AssemblyInformationalVersion(DictaScriptInstaller.BuildVersion.Version)]

namespace DictaScriptInstaller
{
    internal static class Uninstaller
    {
        [STAThread]
        private static int Main(string[] args)
        {
            string installDir = Path.GetFullPath(AppDomain.CurrentDomain.BaseDirectory).TrimEnd(Path.DirectorySeparatorChar);
            string testRoot = Common.ArgValue(args, "/testroot=", "--testroot=");
            bool silent = Common.HasFlag(args, "/S", "/silent", "/quiet", "/Q") || testRoot != null;
            try
            {
                if (!silent)
                {
                    DialogResult answer = MessageBox.Show(
                        "卸载 " + Common.AppName + "？\n将删除程序文件、桌面/开始菜单快捷方式和当前用户的卸载登记。",
                        Common.AppName + " 卸载", MessageBoxButtons.YesNo, MessageBoxIcon.Question);
                    if (answer != DialogResult.Yes) return 2;
                }
                if (Common.IsInstalledProcessRunning(installDir))
                {
                    if (!silent) MessageBox.Show("请先关闭正在运行的 " + Common.AppName + "。", Common.AppName);
                    return 3;
                }
                return Common.CleanupInstallation(installDir, testRoot, true);
            }
            catch (Exception ex)
            {
                if (!silent) MessageBox.Show("卸载失败：" + ex.Message, Common.AppName, MessageBoxButtons.OK, MessageBoxIcon.Error);
                Console.Error.WriteLine(ex.ToString());
                return 1;
            }
        }
    }
}

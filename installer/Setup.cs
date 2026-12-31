using System;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Windows.Forms;

[assembly: AssemblyTitle("DictaScript VoiceAssistant Setup")]
[assembly: AssemblyProduct("DictaScript VoiceAssistant")]
[assembly: AssemblyCompany("DictaScript Contributors")]
[assembly: AssemblyDescription("Per-user installer for DictaScript VoiceAssistant")]
[assembly: AssemblyVersion(DictaScriptInstaller.BuildVersion.AssemblyVersion)]
[assembly: AssemblyFileVersion(DictaScriptInstaller.BuildVersion.AssemblyVersion)]
[assembly: AssemblyInformationalVersion(DictaScriptInstaller.BuildVersion.Version)]

namespace DictaScriptInstaller
{
    internal static class Setup
    {
        [STAThread]
        private static int Main(string[] args)
        {
            bool silent = Common.HasFlag(args, "/S", "/silent", "/quiet", "/Q");
            bool uninstall = Common.HasFlag(args, "/uninstall", "/U");
            string testRoot = Common.ArgValue(args, "/testroot=", "--testroot=");
            string dirArg = Common.ArgValue(args, "/dir=", "/D=", "--dir=");
            string installDir = dirArg != null ? Path.GetFullPath(dirArg) :
                (testRoot != null ? Path.Combine(Path.GetFullPath(testRoot), "program") : Common.DefaultInstallDir());
            if (testRoot != null) silent = true;
            try
            {
                if (uninstall)
                    return Common.CleanupInstallation(installDir, testRoot, false);
                if (!silent)
                {
                    DialogResult answer = MessageBox.Show(
                        "将安装 " + Common.AppName + " " + Common.Version + " 到：\n" + installDir +
                        "\n\n会创建桌面和开始菜单快捷方式，并可在此用户的“应用和功能”中卸载。是否继续？",
                        Common.AppName + " 安装", MessageBoxButtons.OKCancel, MessageBoxIcon.Question);
                    if (answer != DialogResult.OK) return 2;
                }
                if (Common.IsInstalledProcessRunning(installDir))
                {
                    if (!silent) MessageBox.Show("请先关闭正在运行的 " + Common.AppName + " 后再安装。", Common.AppName);
                    return 3;
                }
                Directory.CreateDirectory(installDir);
                string root = Path.GetFullPath(installDir).TrimEnd(Path.DirectorySeparatorChar) + Path.DirectorySeparatorChar;
                Assembly asm = Assembly.GetExecutingAssembly();
                using (Stream payload = asm.GetManifestResourceStream(Common.PayloadResource))
                {
                    if (payload == null) throw new InvalidOperationException("Installer payload is missing.");
                    using (ZipArchive zip = new ZipArchive(payload, ZipArchiveMode.Read))
                    {
                        foreach (ZipArchiveEntry entry in zip.Entries)
                        {
                            string rel = entry.FullName.Replace('/', Path.DirectorySeparatorChar).TrimStart(Path.DirectorySeparatorChar);
                            if (rel.Length == 0) continue;
                            string dest = Path.GetFullPath(Path.Combine(installDir, rel));
                            if (!dest.StartsWith(root, StringComparison.OrdinalIgnoreCase))
                                throw new InvalidDataException("Payload path escapes install directory.");
                            if (rel.EndsWith(Path.DirectorySeparatorChar.ToString()) || entry.Name.Length == 0)
                            {
                                Directory.CreateDirectory(dest);
                                continue;
                            }
                            Directory.CreateDirectory(Path.GetDirectoryName(dest));
                            entry.ExtractToFile(dest, true);
                        }
                    }
                }
                using (Stream un = asm.GetManifestResourceStream(Common.UninstallerResource))
                {
                    if (un == null) throw new InvalidOperationException("Uninstaller resource is missing.");
                    using (FileStream f = new FileStream(Path.Combine(installDir, "uninstall.exe"), FileMode.Create, FileAccess.Write))
                        Common.CopyStream(un, f);
                }
                string exe = Path.Combine(installDir, "DictaScript.exe");
                foreach (string shortcutDir in Common.ShortcutDirectories(testRoot))
                {
                    Directory.CreateDirectory(shortcutDir);
                    Common.CreateShortcut(Path.Combine(shortcutDir, Common.ShortcutName), exe, installDir, Common.AppName);
                }
                if (testRoot == null) Common.WriteUninstallRegistry(installDir);
                if (!silent)
                    MessageBox.Show(Common.AppName + " " + Common.Version + " 安装完成。\n已创建桌面和开始菜单快捷方式。",
                                    Common.AppName, MessageBoxButtons.OK, MessageBoxIcon.Information);
                return 0;
            }
            catch (Exception ex)
            {
                if (!silent) MessageBox.Show("安装失败：" + ex.Message, Common.AppName, MessageBoxButtons.OK, MessageBoxIcon.Error);
                Console.Error.WriteLine(ex.ToString());
                return 1;
            }
        }
    }
}

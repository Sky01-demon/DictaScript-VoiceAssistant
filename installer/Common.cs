using System;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Windows.Forms;
using Microsoft.Win32;

namespace DictaScriptInstaller
{
    internal static class Common
    {
        public const string AppName = "DictaScript 语音助手";
        public const string Version = BuildVersion.Version;
        public const string ShortcutName = "DictaScript 语音助手.lnk";
        public const string PayloadResource = "DictaScript.Payload.zip";
        public const string UninstallerResource = "DictaScript.Uninstaller.exe";
        public const string UninstallRegPath = @"Software\Microsoft\Windows\CurrentVersion\Uninstall\DictaScript-VoiceAssistant";

        public static string DefaultInstallDir()
        {
            return Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
                                Path.Combine("Programs", "DictaScript-VoiceAssistant"));
        }

        public static string ArgValue(string[] args, params string[] prefixes)
        {
            foreach (string a in args)
            {
                foreach (string p in prefixes)
                {
                    if (a.StartsWith(p, StringComparison.OrdinalIgnoreCase))
                        return a.Substring(p.Length).Trim().Trim('"');
                }
            }
            return null;
        }

        public static bool HasFlag(string[] args, params string[] flags)
        {
            foreach (string a in args)
                foreach (string f in flags)
                    if (string.Equals(a, f, StringComparison.OrdinalIgnoreCase)) return true;
            return false;
        }

        public static string[] ShortcutDirectories(string testRoot)
        {
            if (testRoot != null)
                return new[] {
                    Path.Combine(testRoot, "Desktop"),
                    Path.Combine(testRoot, "Programs")
                };
            return new[] {
                Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory),
                Environment.GetFolderPath(Environment.SpecialFolder.Programs)
            };
        }

        public static void CreateShortcut(string lnkPath, string target, string workDir, string description)
        {
            Type shellType = Type.GetTypeFromProgID("WScript.Shell");
            if (shellType == null) throw new InvalidOperationException("WScript.Shell is unavailable.");
            object shell = Activator.CreateInstance(shellType);
            object shortcut = null;
            try
            {
                shortcut = shellType.InvokeMember("CreateShortcut", BindingFlags.InvokeMethod, null, shell,
                                                  new object[] { lnkPath });
                Type st = shortcut.GetType();
                st.InvokeMember("TargetPath", BindingFlags.SetProperty, null, shortcut, new object[] { target });
                st.InvokeMember("WorkingDirectory", BindingFlags.SetProperty, null, shortcut, new object[] { workDir });
                st.InvokeMember("IconLocation", BindingFlags.SetProperty, null, shortcut, new object[] { target + ",0" });
                st.InvokeMember("Description", BindingFlags.SetProperty, null, shortcut, new object[] { description });
                st.InvokeMember("WindowStyle", BindingFlags.SetProperty, null, shortcut, new object[] { 1 });
                st.InvokeMember("Save", BindingFlags.InvokeMethod, null, shortcut, null);
            }
            finally
            {
                if (shortcut != null) Marshal.FinalReleaseComObject(shortcut);
                Marshal.FinalReleaseComObject(shell);
            }
        }

        public static void RemoveShortcuts(string testRoot)
        {
            foreach (string dir in ShortcutDirectories(testRoot))
            {
                try
                {
                    string p = Path.Combine(dir, ShortcutName);
                    if (File.Exists(p)) File.Delete(p);
                }
                catch { }
            }
        }

        public static void WriteUninstallRegistry(string installDir)
        {
            using (RegistryKey key = Registry.CurrentUser.CreateSubKey(UninstallRegPath))
            {
                key.SetValue("DisplayName", AppName);
                key.SetValue("DisplayVersion", Version);
                key.SetValue("Publisher", "DictaScript Contributors");
                key.SetValue("InstallLocation", installDir);
                key.SetValue("DisplayIcon", Path.Combine(installDir, "DictaScript.exe"));
                key.SetValue("UninstallString", "\"" + Path.Combine(installDir, "uninstall.exe") + "\"");
                key.SetValue("NoModify", 1, RegistryValueKind.DWord);
                key.SetValue("NoRepair", 1, RegistryValueKind.DWord);
            }
        }

        public static void RemoveUninstallRegistry()
        {
            try { Registry.CurrentUser.DeleteSubKeyTree(UninstallRegPath, false); }
            catch { }
        }

        public static bool IsInstalledProcessRunning(string installDir)
        {
            string root = Path.GetFullPath(installDir).TrimEnd(Path.DirectorySeparatorChar) + Path.DirectorySeparatorChar;
            foreach (string name in new[] { "DictaScript", "engine" })
            {
                Process[] procs = Process.GetProcessesByName(name);
                try
                {
                    foreach (Process p in procs)
                    {
                        try
                        {
                            string path = p.MainModule.FileName;
                            if (!string.IsNullOrEmpty(path) &&
                                Path.GetFullPath(path).StartsWith(root, StringComparison.OrdinalIgnoreCase))
                                return true;
                        }
                        catch { }
                    }
                }
                finally
                {
                    foreach (Process p in procs) p.Dispose();
                }
            }
            return false;
        }

        public static void CopyStream(Stream src, Stream dst)
        {
            byte[] buf = new byte[131072];
            int n;
            while ((n = src.Read(buf, 0, buf.Length)) > 0) dst.Write(buf, 0, n);
        }

        public static int CleanupInstallation(string installDir, string testRoot, bool selfInside)
        {
            RemoveShortcuts(testRoot);
            if (testRoot == null) RemoveUninstallRegistry();
            string dir = Path.GetFullPath(installDir).TrimEnd(Path.DirectorySeparatorChar);
            if (!Directory.Exists(dir)) return 0;
            if (!selfInside)
            {
                Directory.Delete(dir, true);
                return 0;
            }
            string self = Process.GetCurrentProcess().MainModule.FileName;
            string selfFull = Path.GetFullPath(self);
            foreach (string file in Directory.GetFiles(dir, "*", SearchOption.AllDirectories))
            {
                try
                {
                    if (!string.Equals(Path.GetFullPath(file), selfFull, StringComparison.OrdinalIgnoreCase))
                        File.Delete(file);
                }
                catch { }
            }
            string[] dirs = Directory.GetDirectories(dir, "*", SearchOption.AllDirectories);
            Array.Sort(dirs, (a, b) => b.Length.CompareTo(a.Length));
            foreach (string d in dirs)
            {
                try { Directory.Delete(d, true); } catch { }
            }
            ProcessStartInfo psi = new ProcessStartInfo("cmd.exe",
                "/c ping 127.0.0.1 -n 3 >nul & rmdir /s /q \"" + dir + "\"");
            psi.CreateNoWindow = true;
            psi.UseShellExecute = false;
            psi.WorkingDirectory = Path.GetTempPath();
            Process.Start(psi);
            return 0;
        }
    }
}

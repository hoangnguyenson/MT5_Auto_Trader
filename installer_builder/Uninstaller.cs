using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Windows.Forms;
using Microsoft.Win32;

[assembly: AssemblyTitle("APEX SNIPER VIP Uninstaller")]
[assembly: AssemblyProduct("APEX SNIPER VIP — AI Quant 18D")]
[assembly: AssemblyVersion("2.6.0.0")]
[assembly: AssemblyFileVersion("2.6.0.0")]

namespace ApexSniperUninstaller
{
    static class Program
    {
        [DllImport("user32.dll")]
        private static extern bool SetProcessDPIAware();

        private static void StopProcessesInDirectory(string targetDir)
        {
            if (string.IsNullOrEmpty(targetDir) || !Directory.Exists(targetDir)) return;
            string prefix = Path.GetFullPath(targetDir).TrimEnd(Path.DirectorySeparatorChar) + Path.DirectorySeparatorChar;
            string[] names = new string[] { "ApexSniperVIP", "pythonw", "python" };
            foreach (string procName in names)
            {
                try
                {
                    foreach (Process p in Process.GetProcessesByName(procName))
                    {
                        try
                        {
                            string modPath = p.MainModule != null ? p.MainModule.FileName : "";
                            if (!string.IsNullOrEmpty(modPath) &&
                                Path.GetFullPath(modPath).StartsWith(prefix, StringComparison.OrdinalIgnoreCase))
                            {
                                p.Kill();
                                p.WaitForExit(3000);
                            }
                        }
                        catch { }
                    }
                }
                catch { }
            }
        }

        [STAThread]
        static int Main(string[] args)
        {
            try { SetProcessDPIAware(); } catch { }
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);

            bool silent = false;
            foreach (string a in args)
            {
                if (string.Equals(a, "/S", StringComparison.OrdinalIgnoreCase) ||
                    string.Equals(a, "--silent", StringComparison.OrdinalIgnoreCase))
                {
                    silent = true;
                }
            }

            string appDir = Path.GetDirectoryName(Path.GetFullPath(Application.ExecutablePath));
            if (!silent)
            {
                DialogResult ans = MessageBox.Show(
                    "Bạn có chắc chắn muốn gỡ cài đặt hoàn toàn phần mềm APEX SNIPER VIP khỏi máy tính này không?\n\nThư mục: " + appDir,
                    "Gỡ cài đặt APEX SNIPER VIP",
                    MessageBoxButtons.YesNo,
                    MessageBoxIcon.Question
                );
                if (ans != DialogResult.Yes)
                    return 0;
            }

            StopProcessesInDirectory(appDir);

            try
            {
                string desktopLnk = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory), "APEX SNIPER VIP.lnk");
                if (File.Exists(desktopLnk)) File.Delete(desktopLnk);

                string startMenuDir = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Programs), "APEX SNIPER VIP");
                if (Directory.Exists(startMenuDir)) Directory.Delete(startMenuDir, true);

                Registry.CurrentUser.DeleteSubKeyTree(@"Software\Microsoft\Windows\CurrentVersion\Uninstall\ApexSniperVIP", false);
            }
            catch { }

            try
            {
                ProcessStartInfo psi = new ProcessStartInfo("cmd.exe",
                    "/c timeout /t 2 /nobreak > nul & rmdir /s /q \"" + appDir + "\"");
                psi.WindowStyle = ProcessWindowStyle.Hidden;
                psi.CreateNoWindow = true;
                psi.UseShellExecute = false;
                Process.Start(psi);
            }
            catch { }

            if (!silent)
            {
                MessageBox.Show(
                    "Đã gỡ cài đặt APEX SNIPER VIP thành công!",
                    "Hoàn tất gỡ cài đặt",
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Information
                );
            }
            return 0;
        }
    }
}

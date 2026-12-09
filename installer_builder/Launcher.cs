using System;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using System.Windows.Forms;

[assembly: AssemblyTitle("APEX SNIPER VIP")]
[assembly: AssemblyDescription("APEX SNIPER VIP — AI Quant 18D & Auto Prop Firm / Exness MT5")]
[assembly: AssemblyCompany("APEX SNIPER QUANT")]
[assembly: AssemblyProduct("APEX SNIPER VIP v2.6")]
[assembly: AssemblyVersion("2.6.0.0")]
[assembly: AssemblyFileVersion("2.6.0.0")]

namespace ApexSniperLauncher
{
    static class Program
    {
        [DllImport("user32.dll")]
        private static extern bool SetProcessDPIAware();

        private static string QuoteArg(string arg)
        {
            if (string.IsNullOrEmpty(arg)) return "\"\"";
            if (arg.IndexOfAny(new char[] { ' ', '\t', '"' }) < 0) return arg;
            return "\"" + arg.Replace("\"", "\\\"") + "\"";
        }

        [STAThread]
        static int Main(string[] args)
        {
            try { SetProcessDPIAware(); } catch { }

            string appDir = Path.GetDirectoryName(Path.GetFullPath(Application.ExecutablePath));
            string mainPy = Path.Combine(appDir, "main.py");
            string pywExe = Path.Combine(appDir, "runtime", "pythonw.exe");
            string pyExe = Path.Combine(appDir, "runtime", "python.exe");

            bool useConsole = false;
            StringBuilder extraArgs = new StringBuilder();
            foreach (string a in args)
            {
                if (string.Equals(a, "--console", StringComparison.OrdinalIgnoreCase))
                {
                    useConsole = true;
                    continue;
                }
                extraArgs.Append(" ").Append(QuoteArg(a));
            }

            string runner = useConsole ? pyExe : (File.Exists(pywExe) ? pywExe : pyExe);
            if (!File.Exists(runner) || !File.Exists(mainPy))
            {
                MessageBox.Show(
                    "Chưa tìm thấy môi trường Python Runtime tại:\n" + Path.Combine(appDir, "runtime") +
                    "\n\nVui lòng chạy tệp cài đặt Setup_Apex_Sniper_VIP.exe (có kết nối Internet) để tải tự động nhân Python 3.11 và thư viện AI!",
                    "APEX SNIPER VIP — Thiếu Runtime",
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Warning
                );
                return 2;
            }

            try
            {
                ProcessStartInfo psi = new ProcessStartInfo();
                psi.FileName = runner;
                psi.Arguments = QuoteArg(mainPy) + extraArgs.ToString();
                psi.WorkingDirectory = appDir;
                psi.UseShellExecute = false;
                psi.CreateNoWindow = !useConsole;

                string runtimeDir = Path.Combine(appDir, "runtime");
                string scriptsDir = Path.Combine(runtimeDir, "Scripts");
                string vcDir = Path.Combine(appDir, "vc_redist");
                string oldPath = Environment.GetEnvironmentVariable("PATH") ?? "";
                psi.EnvironmentVariables["PATH"] = runtimeDir + ";" + scriptsDir + ";" + vcDir + ";" + appDir + ";" + oldPath;
                psi.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
                psi.EnvironmentVariables["PYTHONUTF8"] = "1";
                psi.EnvironmentVariables["PYTHONNOUSERSITE"] = "1";
                psi.EnvironmentVariables["PYTHONPATH"] = appDir;
                // Chống nghẽn OpenMP / MKL spinlock gây đơ giật trên máy cấu hình yếu & VPS ít nhân
                psi.EnvironmentVariables["OMP_NUM_THREADS"] = "1";
                psi.EnvironmentVariables["MKL_NUM_THREADS"] = "1";
                psi.EnvironmentVariables["OPENBLAS_NUM_THREADS"] = "1";
                psi.EnvironmentVariables["NUMEXPR_NUM_THREADS"] = "1";
                psi.EnvironmentVariables["OMP_WAIT_POLICY"] = "PASSIVE";
                psi.EnvironmentVariables["KMP_BLOCKTIME"] = "0";

                Process.Start(psi);
                return 0;
            }
            catch (Exception ex)
            {
                MessageBox.Show(
                    "Không thể khởi chạy APEX SNIPER VIP:\n\n" + ex.Message,
                    "APEX SNIPER VIP",
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Error
                );
                return 1;
            }
        }
    }
}

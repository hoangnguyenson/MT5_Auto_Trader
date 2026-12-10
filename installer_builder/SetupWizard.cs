using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.IO.Compression;
using System.Net;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Runtime.InteropServices.ComTypes;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Windows.Forms;
using Microsoft.Win32;

[assembly: AssemblyTitle("APEX SNIPER VIP — Desktop Client")]
[assembly: AssemblyDescription("APEX SNIPER VIP — AI Quant 18D & Prop Firm Auto-Trader for MetaTrader 5")]
[assembly: AssemblyCompany("AURA FX QUANT")]
[assembly: AssemblyProduct("APEX SNIPER VIP v2.8")]
[assembly: AssemblyVersion("2.8.0.0")]
[assembly: AssemblyFileVersion("2.8.0.0")]

namespace ApexSniperSetup
{
    public sealed class SliceStream : Stream
    {
        private readonly Stream _baseStream;
        private readonly long _offset;
        private readonly long _length;
        private long _position;

        public SliceStream(Stream baseStream, long offset, long length)
        {
            _baseStream = baseStream;
            _offset = offset;
            _length = length;
            _position = 0;
            _baseStream.Seek(_offset, SeekOrigin.Begin);
        }

        public override bool CanRead { get { return true; } }
        public override bool CanSeek { get { return true; } }
        public override bool CanWrite { get { return false; } }
        public override long Length { get { return _length; } }

        public override long Position
        {
            get { return _position; }
            set { Seek(value, SeekOrigin.Begin); }
        }

        public override void Flush() { }

        public override int Read(byte[] buffer, int offset, int count)
        {
            long remaining = _length - _position;
            if (remaining <= 0) return 0;
            if (count > remaining) count = (int)remaining;
            _baseStream.Seek(_offset + _position, SeekOrigin.Begin);
            int read = _baseStream.Read(buffer, offset, count);
            _position += read;
            return read;
        }

        public override long Seek(long offset, SeekOrigin origin)
        {
            long target = _position;
            if (origin == SeekOrigin.Begin) target = offset;
            else if (origin == SeekOrigin.Current) target = _position + offset;
            else if (origin == SeekOrigin.End) target = _length + offset;

            if (target < 0) target = 0;
            if (target > _length) target = _length;
            _position = target;
            _baseStream.Seek(_offset + _position, SeekOrigin.Begin);
            return _position;
        }

        public override void SetLength(long value) { throw new NotSupportedException(); }
        public override void Write(byte[] buffer, int offset, int count) { throw new NotSupportedException(); }
    }

    public static class PayloadHelper
    {
        public const string MAGIC = "APEXVIP1";
        public const string PYTHON_EMBED_URL = "https://www.python.org/ftp/python/3.11.9/python-3.11.9-embed-amd64.zip";
        public const string GET_PIP_URL = "https://bootstrap.pypa.io/get-pip.py";

        public static void ConfigureTls()
        {
            try
            {
                // Bật TLS 1.2 (3072) & TLS 1.3 (12288) trên mọi bản Windows 10/11
                SecurityProtocolType proto = SecurityProtocolType.Tls12;
                try { proto |= (SecurityProtocolType)12288; } catch { }
                ServicePointManager.SecurityProtocol = proto;
                ServicePointManager.DefaultConnectionLimit = 16;
            }
            catch
            {
                ServicePointManager.SecurityProtocol = (SecurityProtocolType)3072;
            }
        }

        public const string EMBEDDED_RESOURCE_NAME = "ApexPayload.zip";

        public static bool HasEmbeddedResourcePayload()
        {
            try
            {
                using (Stream s = Assembly.GetExecutingAssembly().GetManifestResourceStream(EMBEDDED_RESOURCE_NAME))
                {
                    return s != null && s.Length > 32;
                }
            }
            catch
            {
                return false;
            }
        }

        public static Stream OpenPayloadStream(string exePath, long zipOffset, long zipLength)
        {
            Stream resStream = Assembly.GetExecutingAssembly().GetManifestResourceStream(EMBEDDED_RESOURCE_NAME);
            if (resStream != null)
            {
                return resStream;
            }
            FileStream fs = new FileStream(exePath, FileMode.Open, FileAccess.Read, FileShare.Read);
            return new SliceStream(fs, zipOffset, zipLength);
        }

        public static bool TryLocatePayload(string exePath, out long zipOffset, out long zipLength)
        {
            zipOffset = 0;
            zipLength = 0;
            if (HasEmbeddedResourcePayload())
            {
                return true;
            }
            FileInfo fi = new FileInfo(exePath);
            if (!fi.Exists || fi.Length < 32) return false;

            using (FileStream fs = new FileStream(exePath, FileMode.Open, FileAccess.Read, FileShare.Read))
            {
                fs.Seek(fi.Length - 16, SeekOrigin.Begin);
                byte[] footer = new byte[16];
                int r = fs.Read(footer, 0, 16);
                if (r != 16) return false;

                long startOff = BitConverter.ToInt64(footer, 0);
                string magicStr = Encoding.ASCII.GetString(footer, 8, 8);
                if (magicStr != MAGIC) return false;
                long len = (fi.Length - 16) - startOff;
                if (startOff <= 0 || len <= 0) return false;

                zipOffset = startOff;
                zipLength = len;
                return true;
            }
        }

        public static void StopProcessesInDirectory(string targetDir)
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

        public static void DownloadFileWithProgress(
            string url,
            string destPath,
            string stepTitle,
            int pctStart,
            int pctEnd,
            Action<int, string> progressCallback)
        {
            ConfigureTls();
            Exception lastErr = null;
            for (int attempt = 1; attempt <= 3; attempt++)
            {
                try
                {
                    HttpWebRequest req = (HttpWebRequest)WebRequest.Create(url);
                    req.UserAgent = "ApexSniperVIP-OnlineSetup/2.6 (Windows NT 10.0; Win64; x64)";
                    req.Timeout = 30000;
                    req.ReadWriteTimeout = 60000;
                    req.AutomaticDecompression = DecompressionMethods.GZip | DecompressionMethods.Deflate;

                    using (HttpWebResponse resp = (HttpWebResponse)req.GetResponse())
                    using (Stream netStream = resp.GetResponseStream())
                    using (FileStream outFs = new FileStream(destPath, FileMode.Create, FileAccess.Write, FileShare.None))
                    {
                        long totalBytes = resp.ContentLength;
                        long downloaded = 0;
                        byte[] buf = new byte[65536];
                        int read;
                        long lastReportTick = 0;

                        while ((read = netStream.Read(buf, 0, buf.Length)) > 0)
                        {
                            outFs.Write(buf, 0, read);
                            downloaded += read;
                            long nowTick = Environment.TickCount;
                            if (progressCallback != null && (nowTick - lastReportTick >= 120 || downloaded == totalBytes))
                            {
                                lastReportTick = nowTick;
                                double mbDone = downloaded / (1024.0 * 1024.0);
                                if (totalBytes > 0)
                                {
                                    double ratio = Math.Min(1.0, (double)downloaded / totalBytes);
                                    int pct = pctStart + (int)Math.Round(ratio * (pctEnd - pctStart));
                                    double mbTotal = totalBytes / (1024.0 * 1024.0);
                                    progressCallback(
                                        pct,
                                        string.Format("{0}: {1:0.0} / {2:0.0} MB ({3:0}%)", stepTitle, mbDone, mbTotal, ratio * 100.0)
                                    );
                                }
                                else
                                {
                                    progressCallback(pctStart + (pctEnd - pctStart) / 2, string.Format("{0}: {1:0.0} MB...", stepTitle, mbDone));
                                }
                            }
                        }
                    }
                    return;
                }
                catch (Exception ex)
                {
                    lastErr = ex;
                    if (attempt < 3)
                    {
                        if (progressCallback != null)
                            progressCallback(pctStart, stepTitle + " (Thử kết nối lại lần " + (attempt + 1) + "/3)...");
                        Thread.Sleep(1500);
                    }
                }
            }
            throw new InvalidOperationException(
                "Không thể tải dữ liệu trực tuyến từ:\n" + url +
                "\n\nVui lòng kiểm tra kết nối mạng Internet / tường lửa rồi bấm cài đặt lại.\nChi tiết: " +
                (lastErr != null ? lastErr.Message : "Network timeout")
            );
        }

        public static int RunHiddenCommand(
            string exePath,
            string arguments,
            string workDir,
            int pctStart,
            int pctEnd,
            string stepPrefix,
            Action<int, string> progressCallback,
            out string tailOutput)
        {
            StringBuilder logTail = new StringBuilder();
            ProcessStartInfo psi = new ProcessStartInfo();
            psi.FileName = exePath;
            psi.Arguments = arguments;
            psi.WorkingDirectory = workDir;
            psi.UseShellExecute = false;
            psi.CreateNoWindow = true;
            psi.RedirectStandardOutput = true;
            psi.RedirectStandardError = true;
            psi.StandardOutputEncoding = Encoding.UTF8;
            psi.StandardErrorEncoding = Encoding.UTF8;

            string runtimeDir = Path.GetDirectoryName(exePath);
            string scriptsDir = Path.Combine(runtimeDir, "Scripts");
            string oldPath = Environment.GetEnvironmentVariable("PATH") ?? "";
            psi.EnvironmentVariables["PATH"] = runtimeDir + ";" + scriptsDir + ";" + workDir + ";" + oldPath;
            psi.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
            psi.EnvironmentVariables["PYTHONUTF8"] = "1";
            psi.EnvironmentVariables["PYTHONNOUSERSITE"] = "1";
            psi.EnvironmentVariables["PIP_DISABLE_PIP_VERSION_CHECK"] = "1";

            int lineCount = 0;
            object syncLock = new object();

            using (Process proc = new Process())
            {
                proc.StartInfo = psi;
                DataReceivedEventHandler handler = (s, ev) =>
                {
                    if (string.IsNullOrWhiteSpace(ev.Data)) return;
                    string line = ev.Data.Trim();
                    lock (syncLock)
                    {
                        lineCount++;
                        if (logTail.Length > 3500)
                            logTail.Remove(0, 1500);
                        logTail.AppendLine(line);
                    }
                    if (progressCallback != null)
                    {
                        double frac = 1.0 - Math.Exp(-lineCount / 18.0);
                        int curPct = Math.Min(pctEnd, pctStart + (int)Math.Round(frac * (pctEnd - pctStart)));
                        string shortLine = line.Length > 86 ? line.Substring(0, 86) + "..." : line;
                        progressCallback(curPct, stepPrefix + " " + shortLine);
                    }
                };

                proc.OutputDataReceived += handler;
                proc.ErrorDataReceived += handler;
                proc.Start();
                proc.BeginOutputReadLine();
                proc.BeginErrorReadLine();
                proc.WaitForExit();
                tailOutput = logTail.ToString().Trim();
                return proc.ExitCode;
            }
        }

        public static bool IsRuntimeAlreadyHealthy(string targetDir)
        {
            string pyExe = Path.Combine(targetDir, "runtime", "python.exe");
            if (!File.Exists(pyExe)) return false;
            try
            {
                string tail;
                int code = RunHiddenCommand(
                    pyExe,
                    "-c \"import PySide6, MetaTrader5, lightgbm, torch, numpy, pandas, requests; print('OK')\"",
                    targetDir,
                    10,
                    12,
                    "Kiểm tra thư viện sẵn có:",
                    null,
                    out tail
                );
                return code == 0 && tail.Contains("OK");
            }
            catch
            {
                return false;
            }
        }

        public static void CopyBundledVcRedistToRuntime(string targetDir)
        {
            string vcDir = Path.Combine(targetDir, "vc_redist");
            string runtimeDir = Path.Combine(targetDir, "runtime");
            if (!Directory.Exists(vcDir) || !Directory.Exists(runtimeDir)) return;
            foreach (string dllPath in Directory.GetFiles(vcDir, "*.dll"))
            {
                try
                {
                    string dst = Path.Combine(runtimeDir, Path.GetFileName(dllPath));
                    File.Copy(dllPath, dst, true);
                }
                catch { }
            }
        }

        public static void PruneDownloadedRuntimeBloat(string runtimeDir)
        {
            string sitePkg = Path.Combine(runtimeDir, "Lib", "site-packages");
            if (!Directory.Exists(sitePkg)) return;

            string[] heavyUnusedDirs = new string[]
            {
                Path.Combine(sitePkg, "torch", "include"),
                Path.Combine(sitePkg, "torch", "test"),
                Path.Combine(sitePkg, "PySide6", "include"),
                Path.Combine(sitePkg, "PySide6", "glue"),
                Path.Combine(sitePkg, "PySide6", "translations")
            };
            foreach (string d in heavyUnusedDirs)
            {
                try { if (Directory.Exists(d)) Directory.Delete(d, true); } catch { }
            }

            string torchLib = Path.Combine(sitePkg, "torch", "lib");
            if (Directory.Exists(torchLib))
            {
                foreach (string f in Directory.GetFiles(torchLib))
                {
                    string low = f.ToLowerInvariant();
                    if (low.EndsWith(".lib") || low.EndsWith(".pdb"))
                    {
                        try { File.Delete(f); } catch { }
                    }
                }
            }
        }

        public static long ComputeDirectorySize(string dirPath)
        {
            long sum = 0;
            try
            {
                foreach (string f in Directory.GetFiles(dirPath, "*", SearchOption.AllDirectories))
                {
                    try { sum += new FileInfo(f).Length; } catch { }
                }
            }
            catch { }
            return sum;
        }

        [ComImport]
        [Guid("00021401-0000-0000-C000-000000000046")]
        private class ShellLinkCoClass
        {
        }

        [ComImport]
        [InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
        [Guid("000214F9-0000-0000-C000-000000000046")]
        private interface IShellLinkW
        {
            void GetPath([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder pszFile, int cch, IntPtr pfd, int fFlags);
            void GetIDList(out IntPtr ppidl);
            void SetIDList(IntPtr pidl);
            void GetDescription([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder pszName, int cch);
            void SetDescription([MarshalAs(UnmanagedType.LPWStr)] string pszName);
            void GetWorkingDirectory([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder pszDir, int cch);
            void SetWorkingDirectory([MarshalAs(UnmanagedType.LPWStr)] string pszDir);
            void GetArguments([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder pszArgs, int cch);
            void SetArguments([MarshalAs(UnmanagedType.LPWStr)] string pszArgs);
            void GetHotkey(out short pwHotkey);
            void SetHotkey(short wHotkey);
            void GetShowCmd(out int piShowCmd);
            void SetShowCmd(int iShowCmd);
            void GetIconLocation([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder pszIconPath, int cch, out int piIcon);
            void SetIconLocation([MarshalAs(UnmanagedType.LPWStr)] string pszIconPath, int iIcon);
            void SetRelativePath([MarshalAs(UnmanagedType.LPWStr)] string pszPathRel, int dwReserved);
            void Resolve(IntPtr hwnd, int fFlags);
            void SetPath([MarshalAs(UnmanagedType.LPWStr)] string pszFile);
        }

        public static void CreateShortcut(string lnkPath, string targetPath, string workDir, string iconPath, string desc)
        {
            try
            {
                string parent = Path.GetDirectoryName(lnkPath);
                if (!string.IsNullOrEmpty(parent))
                    Directory.CreateDirectory(parent);

                IShellLinkW link = (IShellLinkW)(new ShellLinkCoClass());
                link.SetPath(targetPath);
                if (!string.IsNullOrEmpty(workDir))
                    link.SetWorkingDirectory(workDir);
                if (!string.IsNullOrEmpty(iconPath) && File.Exists(iconPath))
                    link.SetIconLocation(iconPath, 0);
                if (!string.IsNullOrEmpty(desc))
                    link.SetDescription(desc);

                IPersistFile file = (IPersistFile)link;
                file.Save(lnkPath, false);
            }
            catch
            {
                // Không làm dừng quá trình cài đặt nếu Antivirus/Controlled Folder Access chặn ghi Desktop
            }
        }

        public static void RegisterUninstaller(string installDir, long approxBytes)
        {
            try
            {
                using (RegistryKey key = Registry.CurrentUser.CreateSubKey(@"Software\Microsoft\Windows\CurrentVersion\Uninstall\ApexSniperVIP"))
                {
                    if (key == null) return;
                    string exeMain = Path.Combine(installDir, "ApexSniperVIP.exe");
                    string uninstExe = Path.Combine(installDir, "Uninstall_Apex_Sniper_VIP.exe");
                    string icoPath = Path.Combine(installDir, "apex_vip_icon.ico");
                    key.SetValue("DisplayName", "APEX SNIPER VIP (AI Quant 18D & Trade Quỹ MT5)");
                    key.SetValue("DisplayIcon", File.Exists(icoPath) ? icoPath : exeMain);
                    key.SetValue("DisplayVersion", "2.6.0");
                    key.SetValue("Publisher", "APEX SNIPER QUANT");
                    key.SetValue("InstallLocation", installDir);
                    key.SetValue("UninstallString", "\"" + uninstExe + "\"");
                    key.SetValue("NoModify", 1, RegistryValueKind.DWord);
                    key.SetValue("NoRepair", 1, RegistryValueKind.DWord);
                    key.SetValue("EstimatedSize", (int)Math.Max(1024, approxBytes / 1024), RegistryValueKind.DWord);
                }
            }
            catch { }
        }

        public static void PerformOnlineInstallation(
            string setupExePath,
            long zipOffset,
            long zipLength,
            string targetDir,
            bool createDesktopIcon,
            bool createStartMenu,
            bool preserveExistingConfig,
            bool reuseExistingRuntime,
            bool registerRegistry,
            Action<int, string> progressCallback)
        {
            ConfigureTls();
            StopProcessesInDirectory(targetDir);
            Directory.CreateDirectory(targetDir);

            if (progressCallback != null)
                progressCallback(3, "📦 [1/4] Đang giải nén mã nguồn cốt lõi & Bộ não AI 18D đã huấn luyện...");

            using (Stream payloadStream = OpenPayloadStream(setupExePath, zipOffset, zipLength))
            using (ZipArchive archive = new ZipArchive(payloadStream, ZipArchiveMode.Read))
            {
                int totalEntries = Math.Max(1, archive.Entries.Count);
                int idx = 0;
                byte[] copyBuf = new byte[65536];

                foreach (ZipArchiveEntry entry in archive.Entries)
                {
                    idx++;
                    string relPath = entry.FullName.Replace('/', Path.DirectorySeparatorChar);
                    if (string.IsNullOrEmpty(relPath)) continue;

                    string fullDest = Path.GetFullPath(Path.Combine(targetDir, relPath));
                    string rootPrefix = Path.GetFullPath(targetDir);
                    if (!rootPrefix.EndsWith(Path.DirectorySeparatorChar.ToString()))
                        rootPrefix += Path.DirectorySeparatorChar;
                    if (!fullDest.StartsWith(rootPrefix, StringComparison.OrdinalIgnoreCase))
                        continue;

                    if (entry.FullName.EndsWith("/") || entry.FullName.EndsWith("\\") || string.IsNullOrEmpty(entry.Name))
                    {
                        Directory.CreateDirectory(fullDest);
                        continue;
                    }

                    string fileNameLower = entry.Name.ToLowerInvariant();
                    if (preserveExistingConfig && File.Exists(fullDest) &&
                        (fileNameLower == "bot_config.json" || fileNameLower == "account_hwm_state.json"))
                    {
                        continue;
                    }

                    string parentDir = Path.GetDirectoryName(fullDest);
                    if (!string.IsNullOrEmpty(parentDir))
                        Directory.CreateDirectory(parentDir);

                    using (Stream inStream = entry.Open())
                    using (FileStream outStream = new FileStream(fullDest, FileMode.Create, FileAccess.Write, FileShare.None))
                    {
                        int read;
                        while ((read = inStream.Read(copyBuf, 0, copyBuf.Length)) > 0)
                        {
                            outStream.Write(copyBuf, 0, read);
                        }
                    }

                    if (progressCallback != null)
                    {
                        int pct = Math.Min(12, 3 + (int)((idx * 9L) / totalEntries));
                        progressCallback(pct, "📦 Giải nén tệp cốt lõi (" + idx + "/" + totalEntries + "): " + entry.Name);
                    }
                }
            }

            string runtimeDir = Path.Combine(targetDir, "runtime");
            string pyExe = Path.Combine(runtimeDir, "python.exe");
            bool skipOnlineDownload = reuseExistingRuntime && IsRuntimeAlreadyHealthy(targetDir);

            if (skipOnlineDownload)
            {
                CopyBundledVcRedistToRuntime(targetDir);
                if (progressCallback != null)
                    progressCallback(94, "⚡ Đã phát hiện thư viện Python 3.11 & AI 18D sẵn có — Cập nhật siêu tốc!");
            }
            else
            {
                Directory.CreateDirectory(runtimeDir);
                Directory.CreateDirectory(Path.Combine(runtimeDir, "Lib", "site-packages"));

                if (!File.Exists(pyExe))
                {
                    string pyZipTmp = Path.Combine(targetDir, "_python_embed_tmp.zip");
                    DownloadFileWithProgress(
                        PYTHON_EMBED_URL,
                        pyZipTmp,
                        "🌐 [2/4] Đang tải Nhân Python 3.11.9 (64-bit) từ Python.org",
                        13,
                        28,
                        progressCallback
                    );

                    if (progressCallback != null)
                        progressCallback(29, "📂 Đang giải nén Nhân Python 3.11.9 vào thư mục cài đặt...");

                    using (ZipArchive pyArc = ZipFile.OpenRead(pyZipTmp))
                    {
                        foreach (ZipArchiveEntry e in pyArc.Entries)
                        {
                            if (string.IsNullOrEmpty(e.Name)) continue;
                            string dstFile = Path.Combine(runtimeDir, e.FullName.Replace('/', Path.DirectorySeparatorChar));
                            string pDir = Path.GetDirectoryName(dstFile);
                            if (!string.IsNullOrEmpty(pDir)) Directory.CreateDirectory(pDir);
                            e.ExtractToFile(dstFile, true);
                        }
                    }
                    try { File.Delete(pyZipTmp); } catch { }
                }

                // Cấu hình python311._pth KHÔNG BOM để nạp được cả thư mục cha (main.py) và site-packages
                string pthFile = Path.Combine(runtimeDir, "python311._pth");
                string pthContent = "python311.zip\r\n.\r\n..\r\nLib\\site-packages\r\nimport site\r\n";
                File.WriteAllText(pthFile, pthContent, new UTF8Encoding(false));

                CopyBundledVcRedistToRuntime(targetDir);

                string pipExe = Path.Combine(runtimeDir, "Scripts", "pip.exe");
                if (!File.Exists(pipExe))
                {
                    string getPipPath = Path.Combine(runtimeDir, "get-pip.py");
                    DownloadFileWithProgress(
                        GET_PIP_URL,
                        getPipPath,
                        "🌐 [2/4] Đang tải trình quản lý gói chính thức (get-pip)",
                        30,
                        34,
                        progressCallback
                    );

                    string pipBootTail;
                    int pipBootCode = RunHiddenCommand(
                        pyExe,
                        "\"" + getPipPath + "\" --no-cache-dir --no-warn-script-location --disable-pip-version-check",
                        targetDir,
                        35,
                        42,
                        "⚙️ Khởi tạo Pip:",
                        progressCallback,
                        out pipBootTail
                    );
                    try { File.Delete(getPipPath); } catch { }
                    if (pipBootCode != 0)
                    {
                        throw new InvalidOperationException("Không thể khởi tạo trình cài gói pip:\n" + pipBootTail);
                    }
                }

                string pipRunner = Path.Combine(targetDir, "vc_redist", "_pip_runner.py");
                string pipInvokePrefix = File.Exists(pipRunner) ? ("\"" + pipRunner + "\"") : "-m pip";

                string coreTail;
                int coreCode = RunHiddenCommand(
                    pyExe,
                    pipInvokePrefix + " install --no-cache-dir --no-warn-script-location --disable-pip-version-check --prefer-binary " +
                    "PySide6-Essentials MetaTrader5 \"lightgbm==4.5.0\" numpy pandas requests",
                    targetDir,
                    43,
                    70,
                    "🌐 [3/4] Tải Giao diện Qt6, MT5 & LightGBM:",
                    progressCallback,
                    out coreTail
                );
                if (coreCode != 0)
                {
                    throw new InvalidOperationException("Lỗi khi tải thư viện Giao diện / MetaTrader5 / LightGBM:\n" + coreTail);
                }

                string torchTail;
                int torchCode = RunHiddenCommand(
                    pyExe,
                    pipInvokePrefix + " install --no-cache-dir --no-warn-script-location --disable-pip-version-check --prefer-binary " +
                    "torch --index-url https://download.pytorch.org/whl/cpu",
                    targetDir,
                    71,
                    92,
                    "🌐 [4/4] Tải Mạng Nơ-ron AI PyTorch 18D:",
                    progressCallback,
                    out torchTail
                );
                if (torchCode != 0)
                {
                    throw new InvalidOperationException("Lỗi khi tải thư viện AI PyTorch CPU:\n" + torchTail);
                }

                // Khôi phục vcomp140.dll chuẩn & dọn file tĩnh không cần thiết để nhẹ ổ đĩa
                CopyBundledVcRedistToRuntime(targetDir);
                if (progressCallback != null)
                    progressCallback(93, "🧹 Đang dọn bộ nhớ đệm & kiểm tra tính toàn vẹn AI 18D...");
                PruneDownloadedRuntimeBloat(runtimeDir);

                if (!IsRuntimeAlreadyHealthy(targetDir))
                {
                    throw new InvalidOperationException("Đã tải xong nhưng kiểm tra nạp thử mô-đun AI/MT5 chưa thành công. Vui lòng thử chạy lại trình cài đặt.");
                }
            }

            string mainExe = Path.Combine(targetDir, "ApexSniperVIP.exe");
            string uninstExe = Path.Combine(targetDir, "Uninstall_Apex_Sniper_VIP.exe");
            string iconPath = Path.Combine(targetDir, "apex_vip_icon.ico");
            if (!File.Exists(iconPath))
                iconPath = Path.Combine(targetDir, "app_icon.ico");

            if (createDesktopIcon && File.Exists(mainExe))
            {
                if (progressCallback != null) progressCallback(96, "🖥️ Đang tạo biểu tượng (Icon) ngoài màn hình Desktop...");
                string desktopLnk = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory), "APEX SNIPER VIP.lnk");
                CreateShortcut(desktopLnk, mainExe, targetDir, iconPath, "APEX SNIPER VIP — AI Quant 18D & Trade Quỹ MT5");
            }

            if (createStartMenu && File.Exists(mainExe))
            {
                if (progressCallback != null) progressCallback(98, "📌 Đang tạo lối tắt trong Start Menu Windows...");
                string smDir = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Programs), "APEX SNIPER VIP");
                Directory.CreateDirectory(smDir);
                CreateShortcut(
                    Path.Combine(smDir, "APEX SNIPER VIP.lnk"),
                    mainExe,
                    targetDir,
                    iconPath,
                    "APEX SNIPER VIP — AI Quant 18D & Trade Quỹ MT5"
                );
                if (File.Exists(uninstExe))
                {
                    CreateShortcut(
                        Path.Combine(smDir, "Gỡ cài đặt APEX SNIPER VIP.lnk"),
                        uninstExe,
                        targetDir,
                        iconPath,
                        "Gỡ cài đặt APEX SNIPER VIP"
                    );
                }
            }

            if (registerRegistry)
            {
                long dirBytes = ComputeDirectorySize(targetDir);
                RegisterUninstaller(targetDir, dirBytes);
            }
            if (progressCallback != null) progressCallback(100, "✅ Đã cài đặt hoàn tất APEX SNIPER VIP!");
        }
    }

    public class SetupForm : Form
    {
        [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Auto)]
        private class MEMORYSTATUSEX
        {
            public uint dwLength;
            public uint dwMemoryLoad;
            public ulong ullTotalPhys;
            public ulong ullAvailPhys;
            public ulong ullTotalPageFile;
            public ulong ullAvailPageFile;
            public ulong ullTotalVirtual;
            public ulong ullAvailVirtual;
            public ulong ullAvailExtendedVirtual;
            public MEMORYSTATUSEX() { this.dwLength = (uint)Marshal.SizeOf(typeof(MEMORYSTATUSEX)); }
        }

        [DllImport("kernel32.dll", CharSet = CharSet.Auto, SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        private static extern bool GlobalMemoryStatusEx([In, Out] MEMORYSTATUSEX lpBuffer);

        private readonly long _zipOffset;
        private readonly long _zipLength;
        private TextBox _txtPath;
        private Button _btnBrowse;
        private CheckBox _chkDesktop;
        private CheckBox _chkStartMenu;
        private CheckBox _chkPreserveCfg;
        private CheckBox _chkReuseRuntime;
        private CheckBox _chkLaunchNow;
        private Label _lblSysCheck;
        private ProgressBar _progressBar;
        private Label _lblStatus;
        private Button _btnInstall;
        private Button _btnClose;
        private bool _installing = false;
        private bool _installedDone = false;

        public SetupForm(long zipOffset, long zipLength)
        {
            _zipOffset = zipOffset;
            _zipLength = zipLength;
            BuildUI();
            UpdateSystemCheck();
        }

        private double GetTotalRamGB()
        {
            try
            {
                MEMORYSTATUSEX mem = new MEMORYSTATUSEX();
                if (GlobalMemoryStatusEx(mem))
                    return Math.Round(mem.ullTotalPhys / (1024.0 * 1024.0 * 1024.0), 1);
            }
            catch { }
            return 4.0;
        }

        private void BuildUI()
        {
            this.Text = "Trình Cài Đặt Siêu Nhẹ APEX SNIPER VIP v2.6 — Web Setup (Tự Động Tải Online)";
            this.ClientSize = new Size(660, 535);
            this.FormBorderStyle = FormBorderStyle.FixedDialog;
            this.MaximizeBox = false;
            this.StartPosition = FormStartPosition.CenterScreen;
            this.BackColor = Color.FromArgb(15, 23, 42);
            this.ForeColor = Color.FromArgb(241, 245, 249);
            this.Font = new Font("Segoe UI", 9.5f, FontStyle.Regular);

            try { this.Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath); } catch { }

            Panel header = new Panel();
            header.Location = new Point(0, 0);
            header.Size = new Size(660, 90);
            header.BackColor = Color.FromArgb(23, 17, 48);

            PictureBox picIcon = new PictureBox();
            picIcon.Location = new Point(18, 17);
            picIcon.Size = new Size(54, 54);
            picIcon.SizeMode = PictureBoxSizeMode.Zoom;
            if (this.Icon != null) picIcon.Image = this.Icon.ToBitmap();
            header.Controls.Add(picIcon);

            Label lblTitle = new Label();
            lblTitle.Text = "APEX SNIPER VIP v2.6 — BỘ CÀI ĐẶT SIÊU NHẸ (ONLINE)";
            lblTitle.Font = new Font("Segoe UI", 13f, FontStyle.Bold);
            lblTitle.ForeColor = Color.FromArgb(253, 224, 71);
            lblTitle.Location = new Point(84, 13);
            lblTitle.Size = new Size(560, 26);
            header.Controls.Add(lblTitle);

            Label lblSub = new Label();
            lblSub.Text = "Tự động tải trực tuyến Python 3.11 + AI LightGBM/PyTorch 18D + Dữ liệu Nến & Tin Tức khi cần\n(Máy cài KHÔNG cần cài sẵn Python — Gửi file cài qua Zalo/Telegram chỉ ~2 MB!)";
            lblSub.Font = new Font("Segoe UI", 8.9f, FontStyle.Regular);
            lblSub.ForeColor = Color.FromArgb(196, 181, 253);
            lblSub.Location = new Point(84, 41);
            lblSub.Size = new Size(562, 40);
            header.Controls.Add(lblSub);
            this.Controls.Add(header);

            _lblSysCheck = new Label();
            _lblSysCheck.Location = new Point(20, 102);
            _lblSysCheck.Size = new Size(620, 54);
            _lblSysCheck.BackColor = Color.FromArgb(30, 41, 59);
            _lblSysCheck.ForeColor = Color.FromArgb(125, 211, 252);
            _lblSysCheck.Font = new Font("Segoe UI", 8.9f, FontStyle.Bold);
            _lblSysCheck.Padding = new Padding(10, 7, 10, 6);
            _lblSysCheck.BorderStyle = BorderStyle.FixedSingle;
            this.Controls.Add(_lblSysCheck);

            Label lblFolder = new Label();
            lblFolder.Text = "📂 Thư mục cài đặt trên máy tính:";
            lblFolder.Font = new Font("Segoe UI", 9.5f, FontStyle.Bold);
            lblFolder.ForeColor = Color.FromArgb(56, 189, 248);
            lblFolder.Location = new Point(20, 168);
            lblFolder.Size = new Size(400, 22);
            this.Controls.Add(lblFolder);

            string defaultDir = Path.Combine(
                Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
                "Programs",
                "ApexSniperVIP"
            );

            _txtPath = new TextBox();
            _txtPath.Text = defaultDir;
            _txtPath.Location = new Point(20, 193);
            _txtPath.Size = new Size(492, 28);
            _txtPath.BackColor = Color.FromArgb(30, 41, 59);
            _txtPath.ForeColor = Color.White;
            _txtPath.BorderStyle = BorderStyle.FixedSingle;
            _txtPath.Font = new Font("Segoe UI", 10f, FontStyle.Regular);
            _txtPath.TextChanged += (s, e) => UpdateSystemCheck();
            this.Controls.Add(_txtPath);

            _btnBrowse = new Button();
            _btnBrowse.Text = "Chọn Thư Mục...";
            _btnBrowse.Location = new Point(520, 191);
            _btnBrowse.Size = new Size(120, 30);
            _btnBrowse.FlatStyle = FlatStyle.Flat;
            _btnBrowse.BackColor = Color.FromArgb(2, 132, 199);
            _btnBrowse.ForeColor = Color.White;
            _btnBrowse.Font = new Font("Segoe UI", 9f, FontStyle.Bold);
            _btnBrowse.Click += OnBrowseClicked;
            this.Controls.Add(_btnBrowse);

            Panel optBox = new Panel();
            optBox.Location = new Point(20, 232);
            optBox.Size = new Size(620, 162);
            optBox.BackColor = Color.FromArgb(30, 41, 59);
            optBox.BorderStyle = BorderStyle.FixedSingle;

            _chkDesktop = CreateOptionCheck("🖥️ Tạo biểu tượng (Icon) ngoài màn hình Desktop (APEX SNIPER VIP)", 14, 10, true, Color.FromArgb(253, 224, 71));
            _chkStartMenu = CreateOptionCheck("📌 Tạo lối tắt phần mềm & bộ gỡ cài đặt trong Start Menu Windows", 14, 40, true, Color.FromArgb(226, 232, 240));
            _chkPreserveCfg = CreateOptionCheck("💾 Giữ nguyên cấu hình tài khoản cũ (nếu đang cài nâng cấp đè lên bản cũ)", 14, 70, true, Color.FromArgb(226, 232, 240));
            _chkReuseRuntime = CreateOptionCheck("⚡ Tái sử dụng thư viện Python/AI nếu máy đã tải trước đó (Cập nhật siêu tốc 3 giây)", 14, 100, true, Color.FromArgb(125, 211, 252));
            _chkLaunchNow = CreateOptionCheck("🚀 Khởi chạy ngay phần mềm APEX SNIPER VIP sau khi cài đặt xong", 14, 130, true, Color.FromArgb(74, 222, 128));

            optBox.Controls.Add(_chkDesktop);
            optBox.Controls.Add(_chkStartMenu);
            optBox.Controls.Add(_chkPreserveCfg);
            optBox.Controls.Add(_chkReuseRuntime);
            optBox.Controls.Add(_chkLaunchNow);
            this.Controls.Add(optBox);

            double pkgMb = Math.Round(_zipLength / (1024.0 * 1024.0), 2);
            _lblStatus = new Label();
            _lblStatus.Text = "Sẵn sàng (Gói lõi siêu nhẹ: " + pkgMb + " MB — Cần kết nối Internet khi cài lần đầu). Bấm [CÀI ĐẶT NGAY]!";
            _lblStatus.Location = new Point(20, 406);
            _lblStatus.Size = new Size(620, 22);
            _lblStatus.ForeColor = Color.FromArgb(147, 197, 253);
            _lblStatus.Font = new Font("Segoe UI", 8.9f, FontStyle.Bold);
            this.Controls.Add(_lblStatus);

            _progressBar = new ProgressBar();
            _progressBar.Location = new Point(20, 432);
            _progressBar.Size = new Size(620, 24);
            _progressBar.Minimum = 0;
            _progressBar.Maximum = 100;
            _progressBar.Value = 0;
            this.Controls.Add(_progressBar);

            _btnInstall = new Button();
            _btnInstall.Text = "🚀 CÀI ĐẶT NGAY";
            _btnInstall.Location = new Point(355, 474);
            _btnInstall.Size = new Size(175, 44);
            _btnInstall.FlatStyle = FlatStyle.Flat;
            _btnInstall.BackColor = Color.FromArgb(5, 150, 105);
            _btnInstall.ForeColor = Color.White;
            _btnInstall.Font = new Font("Segoe UI", 10.5f, FontStyle.Bold);
            _btnInstall.Click += OnInstallClicked;
            this.Controls.Add(_btnInstall);

            _btnClose = new Button();
            _btnClose.Text = "Thoát";
            _btnClose.Location = new Point(540, 474);
            _btnClose.Size = new Size(100, 44);
            _btnClose.FlatStyle = FlatStyle.Flat;
            _btnClose.BackColor = Color.FromArgb(51, 65, 85);
            _btnClose.ForeColor = Color.White;
            _btnClose.Font = new Font("Segoe UI", 9.5f, FontStyle.Bold);
            _btnClose.Click += (s, e) => { if (!_installing) this.Close(); };
            this.Controls.Add(_btnClose);
        }

        private CheckBox CreateOptionCheck(string text, int x, int y, bool isChecked, Color fg)
        {
            CheckBox chk = new CheckBox();
            chk.Text = text;
            chk.Location = new Point(x, y);
            chk.Size = new Size(595, 24);
            chk.Checked = isChecked;
            chk.ForeColor = fg;
            chk.Font = new Font("Segoe UI", 9.1f, FontStyle.Bold);
            return chk;
        }

        private void UpdateSystemCheck()
        {
            bool is64 = Environment.Is64BitOperatingSystem;
            int cores = Environment.ProcessorCount;
            double ramGb = GetTotalRamGB();
            double freeGb = 50.0;
            try
            {
                string root = Path.GetPathRoot(_txtPath.Text.Trim());
                if (!string.IsNullOrEmpty(root))
                {
                    DriveInfo di = new DriveInfo(root);
                    if (di.IsReady) freeGb = Math.Round(di.AvailableFreeSpace / (1024.0 * 1024.0 * 1024.0), 1);
                }
            }
            catch { }

            bool ok = is64 && freeGb >= 1.2 && ramGb >= 2.5;
            string badge = ok ? "✅ ĐẠT CHUẨN CÀI ĐẶT TỐT" : "⚠️ LƯU Ý CẤU HÌNH / DUNG LƯỢNG TRỐNG";
            _lblSysCheck.ForeColor = ok ? Color.FromArgb(74, 222, 128) : Color.FromArgb(251, 191, 36);
            _lblSysCheck.Text =
                "💻 Kiểm tra máy: Windows " + (is64 ? "64-bit" : "32-bit (Cần 64-bit!)") +
                "  |  CPU: " + cores + " luồng  |  RAM: " + ramGb + " GB  |  Ổ đĩa trống: " + freeGb + " GB\n" +
                "👉 " + badge + " (Tối thiểu: Win 10/11 64-bit, RAM >= 4 GB, Trống >= 1.5 GB, Có mạng Internet)";
        }

        private void OnBrowseClicked(object sender, EventArgs e)
        {
            using (FolderBrowserDialog fbd = new FolderBrowserDialog())
            {
                fbd.Description = "Chọn thư mục cài đặt APEX SNIPER VIP:";
                fbd.SelectedPath = _txtPath.Text;
                if (fbd.ShowDialog(this) == DialogResult.OK && !string.IsNullOrEmpty(fbd.SelectedPath))
                {
                    string sel = fbd.SelectedPath.Trim();
                    if (!sel.EndsWith("ApexSniperVIP", StringComparison.OrdinalIgnoreCase))
                        sel = Path.Combine(sel, "ApexSniperVIP");
                    _txtPath.Text = sel;
                }
            }
        }

        private async void OnInstallClicked(object sender, EventArgs e)
        {
            if (_installedDone)
            {
                LaunchInstalledAppAndClose();
                return;
            }
            if (_installing) return;

            if (!Environment.Is64BitOperatingSystem)
            {
                MessageBox.Show(
                    "Phần mềm yêu cầu hệ điều hành Windows 10/11 hoặc Windows Server phiên bản 64-bit (vì MetaTrader 5, LightGBM & PyTorch chạy trên kiến trúc 64-bit).",
                    "Cần Windows 64-bit",
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Error
                );
                return;
            }

            string targetDir = _txtPath.Text.Trim();
            if (string.IsNullOrEmpty(targetDir))
            {
                MessageBox.Show("Vui lòng chọn thư mục cài đặt hợp lệ!", "Thiếu đường dẫn", MessageBoxButtons.OK, MessageBoxIcon.Warning);
                return;
            }

            _installing = true;
            _btnInstall.Enabled = false;
            _btnClose.Enabled = false;
            _btnBrowse.Enabled = false;
            _txtPath.ReadOnly = true;
            _lblStatus.ForeColor = Color.FromArgb(147, 197, 253);

            bool makeDesktop = _chkDesktop.Checked;
            bool makeStartMenu = _chkStartMenu.Checked;
            bool preserveCfg = _chkPreserveCfg.Checked;
            bool reuseRuntime = _chkReuseRuntime.Checked;
            string selfExe = Application.ExecutablePath;

            try
            {
                await Task.Run(() =>
                {
                    PayloadHelper.PerformOnlineInstallation(
                        selfExe,
                        _zipOffset,
                        _zipLength,
                        targetDir,
                        makeDesktop,
                        makeStartMenu,
                        preserveCfg,
                        reuseRuntime,
                        true,
                        (pct, msg) =>
                        {
                            if (!this.IsDisposed && this.IsHandleCreated)
                            {
                                this.BeginInvoke((Action)(() =>
                                {
                                    _progressBar.Value = Math.Max(0, Math.Min(100, pct));
                                    _lblStatus.Text = msg;
                                }));
                            }
                        }
                    );
                });

                _installing = false;
                _installedDone = true;
                _progressBar.Value = 100;
                _lblStatus.ForeColor = Color.FromArgb(74, 222, 128);
                _lblStatus.Text = "🎉 Đã tải thư viện & cài đặt thành công vào: " + targetDir;
                _btnClose.Enabled = true;
                _btnInstall.Enabled = true;
                _btnInstall.Text = "✅ MỞ TOOL NGAY";

                if (_chkLaunchNow.Checked)
                {
                    LaunchInstalledAppAndClose();
                }
                else
                {
                    MessageBox.Show(
                        "🎉 Đã cài đặt trực tuyến APEX SNIPER VIP thành công!\n\n" +
                        "• Thư mục: " + targetDir + "\n" +
                        (makeDesktop ? "• Đã tạo biểu tượng 'APEX SNIPER VIP' ngoài màn hình Desktop.\n" : "") +
                        "• Dữ liệu nến lịch sử & tin tức sẽ tự động đồng bộ trực tuyến ngay khi mở tool!",
                        "Cài Đặt Hoàn Tất",
                        MessageBoxButtons.OK,
                        MessageBoxIcon.Information
                    );
                }
            }
            catch (Exception ex)
            {
                Exception rootEx = ex;
                while (rootEx.InnerException != null) rootEx = rootEx.InnerException;
                _installing = false;
                _btnInstall.Enabled = true;
                _btnClose.Enabled = true;
                _btnBrowse.Enabled = true;
                _txtPath.ReadOnly = false;
                _lblStatus.ForeColor = Color.FromArgb(248, 113, 113);
                _lblStatus.Text = "❌ Lỗi cài đặt: " + rootEx.Message;
                MessageBox.Show("Gặp lỗi trong quá trình tải / cài đặt:\n\n" + rootEx.Message, "Lỗi Cài Đặt", MessageBoxButtons.OK, MessageBoxIcon.Error);
            }
        }

        private void LaunchInstalledAppAndClose()
        {
            try
            {
                string mainExe = Path.Combine(_txtPath.Text.Trim(), "ApexSniperVIP.exe");
                if (File.Exists(mainExe))
                {
                    ProcessStartInfo psi = new ProcessStartInfo(mainExe);
                    psi.WorkingDirectory = _txtPath.Text.Trim();
                    psi.UseShellExecute = true;
                    Process.Start(psi);
                }
            }
            catch { }
            this.Close();
        }
    }

    static class Program
    {
        [DllImport("user32.dll")]
        private static extern bool SetProcessDPIAware();

        [STAThread]
        static int Main(string[] args)
        {
            try { SetProcessDPIAware(); } catch { }
            PayloadHelper.ConfigureTls();
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);

            string selfExe = Application.ExecutablePath;
            long zipOffset, zipLength;
            if (!PayloadHelper.TryLocatePayload(selfExe, out zipOffset, out zipLength))
            {
                MessageBox.Show(
                    "Không tìm thấy dữ liệu gói cài đặt bên trong tệp Setup EXE này.\nHãy chạy BUILD_INSTALLER_EXE.bat để đóng gói đầy đủ.",
                    "APEX SNIPER VIP Setup",
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Error
                );
                return 2;
            }

            bool silent = false;
            bool noDesktop = false;
            bool noReg = false;
            string customDir = null;
            foreach (string arg in args)
            {
                if (string.Equals(arg, "/S", StringComparison.OrdinalIgnoreCase) ||
                    string.Equals(arg, "--silent", StringComparison.OrdinalIgnoreCase))
                {
                    silent = true;
                }
                else if (string.Equals(arg, "/NODESKTOP", StringComparison.OrdinalIgnoreCase))
                {
                    noDesktop = true;
                }
                else if (string.Equals(arg, "/NOREG", StringComparison.OrdinalIgnoreCase))
                {
                    noReg = true;
                }
                else if (arg.StartsWith("/D=", StringComparison.OrdinalIgnoreCase))
                {
                    customDir = arg.Substring(3).Trim('"');
                }
            }

            if (silent)
            {
                string targetDir = string.IsNullOrEmpty(customDir)
                    ? Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Programs", "ApexSniperVIP")
                    : customDir;
                try
                {
                    PayloadHelper.PerformOnlineInstallation(
                        selfExe,
                        zipOffset,
                        zipLength,
                        targetDir,
                        !noDesktop,
                        !noDesktop,
                        true,
                        true,
                        !noReg,
                        (pct, msg) =>
                        {
                            try { Console.WriteLine("[" + pct + "%] " + msg); } catch { }
                        }
                    );
                    return 0;
                }
                catch (Exception ex)
                {
                    try { File.WriteAllText(Path.Combine(targetDir, "setup_silent_error.log"), ex.ToString()); } catch { }
                    return 1;
                }
            }

            Application.Run(new SetupForm(zipOffset, zipLength));
            return 0;
        }
    }
}

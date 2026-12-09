using System;
using System.Diagnostics;
using System.IO;
using System.IO.Compression;
using System.Linq;
using System.Reflection;
using System.Security.Cryptography;
using System.Text;
using System.Threading;

internal static class Setup
{
    const string AppName = "一键分发工具";
    const string MainExe = AppName + ".exe";
    static Stream Resource(string name)
    {
        Stream stream = Assembly.GetExecutingAssembly().GetManifestResourceStream(name);
        if (stream == null) throw new InvalidDataException("安装包缺少 " + name);
        return stream;
    }

    static void Extract(string root)
    {
        string expected;
        using (var reader = new StreamReader(Resource("sha.txt"))) expected = reader.ReadToEnd().Trim();
        using (Stream payload = Resource("bundle.zip"))
        {
            Console.WriteLine("正在校验完整安装包…");
            using (var hash = SHA256.Create())
            {
                string actual = BitConverter.ToString(hash.ComputeHash(payload)).Replace("-", "");
                if (!actual.Equals(expected, StringComparison.OrdinalIgnoreCase))
                    throw new InvalidDataException("安装包校验失败，请重新传输完整文件。");
            }
            payload.Position = 0;
            using (var zip = new ZipArchive(payload, ZipArchiveMode.Read))
            {
                // 最后才替换入口；单个文件即使中途失败，也不留下半份。
                string prefix = Path.GetFullPath(root).TrimEnd(Path.DirectorySeparatorChar) + Path.DirectorySeparatorChar;
                var entries = zip.Entries.OrderBy(e => e.FullName == MainExe).ToList();
                long total = entries.Sum(e => e.Length), done = 0;
                int progress = -1;
                foreach (var entry in entries)
                {
                    string dest = Path.GetFullPath(Path.Combine(root, entry.FullName));
                    if (!dest.StartsWith(prefix, StringComparison.OrdinalIgnoreCase)) throw new InvalidDataException("无效安装路径");
                    string parent = Path.GetDirectoryName(dest);
                    Directory.CreateDirectory(parent);
                    string temp = Path.Combine(parent, Guid.NewGuid().ToString("N") + ".tmp");
                    try
                    {
                        using (Stream input = entry.Open())
                        using (var output = new FileStream(temp, FileMode.CreateNew, FileAccess.Write))
                        {
                            input.CopyTo(output);
                            if (output.Length != entry.Length) throw new InvalidDataException("文件不完整：" + dest);
                        }
                        if (File.Exists(dest)) File.Replace(temp, dest, null);
                        else File.Move(temp, dest);
                    }
                    finally { if (File.Exists(temp)) File.Delete(temp); }
                    done += entry.Length;
                    int step = (int)(done * 10 / total);
                    if (step != progress) { progress = step; Console.WriteLine("安装进度：" + (step * 10) + "%"); }
                }
            }
        }
    }

    static void CheckMpau(string root)
    {
        string mpau = Path.Combine(root, "multi-platform-auto-upload");
        var info = new ProcessStartInfo(Path.Combine(mpau, "runtime", "python.exe"), "-X utf8 -m mpau_cli --help");
        info.WorkingDirectory = mpau;
        info.UseShellExecute = false;
        info.RedirectStandardOutput = true;
        using (var cmd = Process.Start(info))
        {
            cmd.StandardOutput.ReadToEnd();
            cmd.WaitForExit();
            if (cmd.ExitCode != 0) throw new Exception("mpau 启动失败，请保留上方的具体错误。");
        }
    }

    static void CreateShortcut(string root)
    {
        string exe = Path.Combine(root, MainExe);
        string desktop = Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory);
        dynamic shell = Activator.CreateInstance(Type.GetTypeFromProgID("WScript.Shell", true));
        dynamic link = shell.CreateShortcut(Path.Combine(desktop, AppName + ".lnk"));
        link.TargetPath = exe;
        link.WorkingDirectory = root;
        link.IconLocation = exe + ",0";
        link.Save();
    }

    [STAThread]
    static int Main(string[] args)
    {
        bool verify = args.Length == 2 && args[0] == "--verify-install";
        bool update = args.Length == 2 && args[0] == "--update-dir";
        bool office = args.Length == 1 && args[0] == "--office-install";
        try
        {
            Console.OutputEncoding = Encoding.UTF8;
            string root = verify || update ? Path.GetFullPath(args[1]) :
                Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), AppName);
            if (update && !File.Exists(Path.Combine(root, MainExe)))
                throw new IOException("更新目录里没有找到原来的分发工具。");
            string share = null;
            if (office)
            {
                // 从 \\server\share\更新目录\v版本号\安装包.exe 启动，目录不写死在客户端。
                string versionDir = Path.GetDirectoryName(Assembly.GetExecutingAssembly().Location);
                share = Path.GetDirectoryName(versionDir);
                if (share == null || !share.StartsWith(@"\\") || share.StartsWith(@"\\?\") ||
                    share.StartsWith(@"\\.\") || !File.Exists(Path.Combine(share, "latest.json")))
                    throw new IOException(@"请用 \\服务器\共享名 的网络路径打开办公室更新目录，再运行办公室安装。");
            }
            Console.WriteLine("一键分发工具 · 完整离线安装\n安装目录：" + root);
            bool first;
            using (var installLock = new Mutex(true, @"Local\YJFF_Offline_Install", out first))
            {
                if (!first) throw new IOException("另一个安装窗口正在运行。");
                Extract(root);
                CheckMpau(root);
                if (office)
                {
                    string dest = Path.Combine(root, "office-update-source.txt");
                    string temp = dest + "." + Guid.NewGuid().ToString("N") + ".tmp";
                    try
                    {
                        File.WriteAllText(temp, share, new UTF8Encoding(false));
                        if (File.Exists(dest)) File.Replace(temp, dest, null);
                        else File.Move(temp, dest);
                    }
                    finally { if (File.Exists(temp)) File.Delete(temp); }
                }
                Console.WriteLine("安装完成，mpau 已通过启动检查。");
                if (!verify)
                {
                    if (!update) CreateShortcut(root);
                    Process.Start(new ProcessStartInfo(Path.Combine(root, MainExe)) { WorkingDirectory = root });
                }
            }
            return 0;
        }
        catch (Exception ex)
        {
            Console.Error.WriteLine("安装未完成：" + ex.Message);
            if (!verify && !update) { Console.WriteLine("请关闭分发工具和它打开的浏览器后重试。按回车退出。"); Console.ReadLine(); }
            return 1;
        }
    }
}

using System;
using System.Diagnostics;
using System.IO;
using System.Threading;
using System.Windows.Forms;

internal static class Launcher {
    const string Python = @".venv\Scripts\python.exe";
    const string PythonW = @".venv\Scripts\pythonw.exe";
    const string Ready = @".venv\video-v1.ready";
    static Form progress;

    static void Status(string text) {
        if (progress == null) {
            progress = new Form {
                Text = "WinSkydive", Width = 410, Height = 130,
                StartPosition = FormStartPosition.CenterScreen,
                FormBorderStyle = FormBorderStyle.FixedDialog, ControlBox = false
            };
            progress.Controls.Add(new Label {Left = 18, Top = 16, Width = 365, Height = 28});
            progress.Controls.Add(new ProgressBar {
                Left = 18, Top = 50, Width = 355, Style = ProgressBarStyle.Marquee
            });
            progress.Show();
        }
        progress.Controls[0].Text = text;
        progress.Refresh();
    }

    static int Run(string program, string args) {
        var info = new ProcessStartInfo(program, args) {
            UseShellExecute = false, CreateNoWindow = true,
            WorkingDirectory = Environment.CurrentDirectory
        };
        using (var process = Process.Start(info)) {
            if (progress != null) {
                while (!process.WaitForExit(60)) Application.DoEvents();
            } else {
                process.WaitForExit();
            }
            return process.ExitCode;
        }
    }

    static void Install() {
        if (!File.Exists(Python) || !File.Exists(PythonW)) {
            Status("正在创建 Python 3.12 运行环境…");
            string py = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Windows), "py.exe");
            if (Run(py, "-3.12 -m venv .venv") != 0)
                throw new Exception("请安装 Python 3.12 x64，包含启动器、venv 和 Tcl/Tk。");
        }
        if (!File.Exists(Ready)) {
            Status("正在安装桌面和语音组件…");
            if (Run(Python, "-c \"import sys,struct,tkinter; sys.exit(sys.version_info[:2]!=(3,12) or struct.calcsize('P')!=8)\"") != 0)
                throw new Exception("需要带有 Tk 的 Python 3.12 x64。");
            string source = Directory.Exists("wheels") && Directory.GetFiles("wheels","sherpa_onnx-*.whl").Length > 0
                && Directory.GetFiles("wheels","windows_capture-*.whl").Length > 0
                && Directory.GetFiles("wheels","opencv_python-*.whl").Length > 0
                && Directory.GetFiles("wheels","websockets-*.whl").Length > 0
                ? "--no-index --find-links wheels " : "--only-binary=:all: ";
            if (Run(Python, "-m pip install --disable-pip-version-check --no-input " + source +
                    "--require-hashes -r requirements.txt") != 0 ||
                Run(Python, "-c \"import tkinter, PIL, sounddevice, sherpa_onnx, numpy, windows_capture, cv2, websockets\"") != 0)
                throw new Exception("安装失败。请检查网络、目录写入权限及依赖包是否完整。");
            File.WriteAllText(Ready, "ready");
        }
        foreach (string file in new[]{"encoder.int8.onnx","decoder.onnx","joiner.int8.onnx","tokens.txt"})
            if (!File.Exists(Path.Combine("asr",file))) Status("正在下载并校验离线语音模型…");
        if (Run(Python, "prepare.py") != 0)
            throw new Exception("准备运行环境失败，请检查项目文件。");
        if (progress != null) { progress.Dispose(); progress = null; }
        if (!File.Exists(@".venv\controls.exe") || !File.Exists(@"asr\encoder.int8.onnx") ||
            !File.Exists(@"asr\decoder.onnx") || !File.Exists(@"asr\joiner.int8.onnx") ||
            !File.Exists(@"asr\tokens.txt"))
            MessageBox.Show("控件识别或语音资源不完整，可先使用文字和截图模式。下次启动将重试。", "WinSkydive");
    }

    [STAThread]
    static int Main() {
        Application.EnableVisualStyles();
        bool first;
        using (var mutex = new Mutex(true, @"Local\WinSkydive.Preview.Launcher", out first)) {
            if (!first) {
                MessageBox.Show("助手已在运行，请查看屏幕底部浮窗。", "WinSkydive");
                return 0;
            }
            try {
                Environment.CurrentDirectory = AppDomain.CurrentDomain.BaseDirectory;
                Environment.SetEnvironmentVariable("PYTHONUTF8", "1");
                Environment.SetEnvironmentVariable("PYTHONNOUSERSITE", "1");
                Environment.SetEnvironmentVariable("PYTHONDONTWRITEBYTECODE", "1");
                Environment.SetEnvironmentVariable("PYTHONPATH", null);
                Environment.SetEnvironmentVariable("WINSKYDIVE_PREVIEW", "1");
                Install();
                if (Run(PythonW, "run.py") != 0)
                    throw new Exception("程序意外退出。请检查运行环境，或使用 .venv\\Scripts\\python.exe run.py 查看详情。");
                return 0;
            } catch (Exception ex) {
                if (progress != null) progress.Dispose();
                MessageBox.Show(ex.Message, "WinSkydive 启动失败", MessageBoxButtons.OK, MessageBoxIcon.Error);
                return 1;
            }
        }
    }
}

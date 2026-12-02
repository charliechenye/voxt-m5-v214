# Typeless 测试说明

感谢您帮忙测 Typeless。这组结果用在 Voxt 的 NAACL 2027 System Demonstrations 论文里，和 Wispr Flow 等听写产品放在同一张表里比较：同一批公开测试录音，测 Typeless 从松开快捷键到文字写完要等多久，以及它写出的文字。

- **录音**：AASR-Bench 公开数据集里的 150 段，英文 67 段、普通话 83 段，共 38.1 分钟。脚本自动下载，并按数据集的校验和核对。
- **怎么测**：脚本把录音通过虚拟麦克风实时播给 Typeless，替您按住 fn 说话，再记录一个专用文本窗口（E1 Sink）里每次文字变化的时间。写作质量的评分由我们收到结果后统一做。
- **用时**：全程约 1.5 小时。其中正式跑约 65 分钟，这段时间脚本在模拟按键，这台 Mac 不能用，最好找一段不用电脑的时间跑。
- **回传内容**：结果包里只有 Typeless 写出的文字、计时、应用版本和机器型号，没有音频，也没有您的个人信息。

## 需要的环境

- Apple 芯片的 Mac，macOS 13 或更新。
- Typeless 的 macOS 版，已登录，套餐是 Pro。
- Xcode 命令行工具，里面有 Python 3 和编译脚本要用的 Swift。终端里运行 `xcode-select -p` 能打印出路径就是已经装好；没装的话运行 `xcode-select --install`。
- 虚拟声卡 BlackHole 2ch：`brew install blackhole-2ch`，或者从 <https://existential.audio/blackhole/> 下载安装包，安装时要输入开机密码。装好后，“系统设置 → 声音 → 输入”里能看到 BlackHole 2ch。

## 开始前的设置

1. **Typeless**
   - 快捷键设成按住 fn 说话。如果 fn 设不了，换一个能按住的键，告诉我是哪个键，我改一下脚本。
   - 麦克风选“系统默认”或 BlackHole 2ch。
   - 语言里要有英语和中文（普通话）。
   - 其余保持默认。如果账号里有个人词典、自定义语气或写作风格，测试期间方便的话先关掉；不方便的话，告诉我开着哪些，我们在论文里注明。
2. **键盘**：系统设置 → 键盘，“按下 🌐 键时”选“不执行任何操作”，免得按 fn 时弹出表情或系统听写。
3. **声音**：系统设置 → 声音 → 输入，选 BlackHole 2ch。
4. **辅助功能**：系统设置 → 隐私与安全性 → 辅助功能，打开“终端”（用 iTerm 的话打开 iTerm）。脚本要靠它模拟按住 fn。
5. **退出别的听写软件**：Wispr Flow、Voxt、VoiceInk 这类会响应 fn 或快捷键的软件都先退出。
6. **电源和网络**：插上电源；网络用平时的就行，记一下是 Wi-Fi 还是有线、有没有开 VPN。

## 第一步：解压、准备和试跑（约 15 分钟）

把收到的 `voxt-m5-v214-runner.zip` 放在“下载”文件夹，打开终端，依次运行：

```bash
mkdir -p "$HOME/code" && cd "$HOME/code"
unzip -o "$HOME/Downloads/voxt-m5-v214-runner.zip"
cd "$HOME/code/voxt-m5-v214/code/e1"
export W6="$HOME/code/typeless-run"
python3 hardware/v214.py prepare "$W6" --part 6
caffeinate -dimsu python3 hardware/v214.py pilot "$W6" --part 6
python3 hardware/v214.py llmcheck "$W6" --part 6
```

- **prepare**：先编译回放驱动和 E1 Sink 窗口，再下载 150 段录音并核对，应打印 `wrote 150 rows … 38.1 minutes of audio`，最后一行是 `plan OK`，上面一行写着 Typeless 的版本号。下载连不上 huggingface.co 时，先运行 `export HF_ENDPOINT=https://hf-mirror.com` 再重跑 prepare，脚本照样核对校验和。报 `Typeless.app is not an app` 是 Typeless 不在“应用程序”文件夹里；报 `the system default input is … not BlackHole 2ch` 是系统输入还没选 BlackHole 2ch。改好后重跑 prepare 即可。
- **pilot**（试跑）：会弹出 E1 Sink 窗口，用 2 段英文录音先热身一遍、再正式试一遍。结果表里 `v214-typeless-en` 一行应是 `2/2`。
- **llmcheck**：应打印 `v214-typeless (other, version …): 2 of 2 dictations written`，最后一行是 `OK`。

如果不是这样，请检查 Typeless 有没有登录、手动按住 fn 能不能说话、系统输入是不是 BlackHole 2ch、Wispr Flow 之类有没有退出。改好后删掉试跑目录再试：

```bash
rm -rf "$W6/pilot"
caffeinate -dimsu python3 hardware/v214.py pilot "$W6" --part 6
python3 hardware/v214.py llmcheck "$W6" --part 6
```

## 第二步：正式跑和打包（约 65 分钟）

```bash
caffeinate -dimsu python3 hardware/v214.py run "$W6" --part 6 &&
python3 hardware/v214.py pack "$W6" --part 6 && open -R "$W6/other-apps-part6-results.zip"
```

英文 67 段、普通话 83 段各跑一遍，每种语言先热身 3 段。跑的时候请不要动键盘鼠标，E1 Sink 窗口留在最前面。中途要停就按 Ctrl-C。之后重新打开终端时，先 `cd "$HOME/code/voxt-m5-v214/code/e1"`、`export W6="$HOME/code/typeless-run"`，再运行同一条命令，会从停下的地方接着跑。

跑完后 Finder 会选中 `other-apps-part6-results.zip`，把它发回给我就好。另外麻烦告诉我三件事：

- 网络是 Wi-Fi 还是有线，有没有开 VPN，大致在国内还是海外；
- 中途有没有掉线或换过网络；
- 有没有改过 Typeless 的设置，比如个人词典、语气。

## 跑完以后

- 系统输入切回原来的麦克风。
- 这 150 段会出现在 Typeless 的历史记录里，可以删掉。
- 辅助功能里给终端的权限可以关掉。
- `$HOME/code/voxt-m5-v214` 和 `$HOME/code/typeless-run` 两个文件夹可以删掉。

## 出问题时

把终端里报错的那几行截图发给我，再附上那一格的 `driver.log`：试跑在 `$W6/pilot/v214-typeless-en/driver.log`，正式跑在 `$W6/main/v214-typeless-en/` 或 `$W6/main/v214-typeless-zh/` 下。

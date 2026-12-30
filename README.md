# The Desert Kingdom 去马赛克补丁 / Mosaic Remover

适用于 **The Desert Kingdom Final 3.1.1 win**（Unity Mono，含 `DLC_1`）的去马赛克补丁。

> 本仓库只包含补丁脚本与说明文档，**不包含任何游戏本体文件、资源或美术内容**。使用前请自备正版游戏。

## 原理

游戏中的马赛克并非画在贴图里，而是每个 `SWS.GO_Girl` 身上的独立覆盖层物体 `mozaic`（挂在 `Hips` 骨骼下，使用 `material_mozic` + ShaderGraph `shader_mazic` 做屏幕空间像素化）。游戏逻辑统一通过：

```csharp
public void SetMozaicVisible(bool visible) => _mozaic.SetActive(visible);
```

来显示它，且所有调用点传入的都是 `true`。本补丁只改 `Assembly-CSharp.dll` 里的 **1 个字节**（IL 指令 `ldarg.1` → `ldc.i4.0`），让该方法恒为 `_mozaic.SetActive(false)`，从而本体与 DLC、所有角色通用地去除马赛克。

- 不修改存档、贴图、视频或资源包
- 不联网、不依赖第三方库（补丁脚本仅用 Python 标准库）
- 改动前自动备份原始 DLL，支持一键还原

## 使用方法（Windows）

1. 确保本机有 Python 3.8+（Windows 商店版或 python.org 安装版均可）。
2. 将本目录放在游戏目录旁边（或游戏根目录内），双击 `应用去马赛克补丁.bat`。
3. 看到 `复核通过` 后启动游戏。

其他操作：

| 文件 | 作用 |
|---|---|
| `应用去马赛克补丁.bat` | 打补丁（自动备份；已打过会自动跳过） |
| `还原原版.bat` | 从备份恢复原始 DLL |
| `检查状态.bat` | 查看当前状态：原始版 / 已打补丁 / 未知 |
| `patch_mozaic.py` | 实际执行脚本（`check` / `apply` / `restore`，可加 `--game <游戏目录>`） |

命令行示例：

```bat
py -3 patch_mozaic.py check   --game "D:\Games\The_Desert_Kingdom_Final_3.1.1_win"
py -3 patch_mozaic.py apply   --game "D:\Games\The_Desert_Kingdom_Final_3.1.1_win"
py -3 patch_mozaic.py restore --game "D:\Games\The_Desert_Kingdom_Final_3.1.1_win"
```

更新游戏后若 DLL 结构变化，脚本会拒绝写入并提示「IL 形状与预期不符」，不会损坏文件。


## 免责声明

本项目仅供学习交流与个人使用。请支持正版。因使用本补丁产生的任何问题由使用者自行承担。

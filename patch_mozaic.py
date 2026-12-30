#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
The Desert Kingdom (Final 3.1.1, Unity Mono) 去马赛克补丁工具
================================================================

原理（详见同目录《维护说明_给未来的AI.md》）：
  游戏里每个 SWS.GO_Girl 实例有一个 `_mozaic` 子物体（挂在 Hips 下，
  用内置 Quad + 材质 material_mozic + ShaderGraph shader_mazic 做屏幕空间像素化）。
  所有打开马赛克的逻辑最终都调用同一个方法：

      SWS.GO_Girl.SetMozaicVisible(bool visible)
        IL_0000  ldarg.0
        IL_0001  ldfld   GameObject GO_Girl::_mozaic
        IL_0006  ldarg.1                 <-- 0x03
        IL_0007  callvirt GameObject::SetActive(bool)
        IL_000c  ret

  本工具用纯 Python 解析 PE + .NET 元数据，按名字找到该方法与 `_mozaic` 字段，
  校验 IL 后把 IL_0006 的 ldarg.1(0x03) 改成 ldc.i4.0(0x16)，
  于是每次调用都等价于 `_mozaic.SetActive(false)` —— 马赛克覆盖层永远不会显示。

用法：
  python patch_mozaic.py check    [--game <游戏目录|exe|数据目录|dll>]
  python patch_mozaic.py apply    [--game ...]   # 首次自动备份 -> 打补丁
  python patch_mozaic.py restore  [--game ...]   # 从备份还原

只用标准库，Python 3.8+ 即可。
"""
import os
import sys
import glob
import shutil
import hashlib
import struct
import argparse

DLL_REL = os.path.join("The_Desert_Kingdom_Slave_Hunter_Data", "Managed", "Assembly-CSharp.dll")
TYPE_NS = "SWS"
TYPE_NAME = "GO_Girl"
METHOD_NAME = "SetMozaicVisible"
FIELD_NAME = "_mozaic"
BACKUP_SUFFIX = ".orig.bak"

# 期望的补丁前后 IL 形状（13 字节）
ORIG_OP_LDARG1 = 0x03
PATCHED_OP_LDC_I4_0 = 0x16


# --------------------------------------------------------------------------- #
# PE / 元数据解析（纯标准库）
# --------------------------------------------------------------------------- #
class PEFile:
    def __init__(self, data):
        self.data = data
        if data[:2] != b"MZ":
            raise ValueError("不是有效的 PE 文件（缺少 MZ 头）")
        self.pe = struct.unpack_from("<I", data, 0x3C)[0]
        if data[self.pe:self.pe + 4] != b"PE\0\0":
            raise ValueError("不是有效的 PE 文件（缺少 PE 签名）")
        self.num_sections = struct.unpack_from("<H", data, self.pe + 6)[0]
        opt_size = struct.unpack_from("<H", data, self.pe + 20)[0]
        opt = self.pe + 24
        magic = struct.unpack_from("<H", data, opt)[0]
        if magic == 0x10B:      # PE32
            dd_off = opt + 96
        elif magic == 0x20B:    # PE32+
            dd_off = opt + 112
        else:
            raise ValueError("未知的 OptionalHeader magic: 0x%X" % magic)
        # DataDirectory[14] = CLR Runtime Header
        self.cli_rva, self.cli_size = struct.unpack_from("<II", data, dd_off + 14 * 8)
        if self.cli_rva == 0 or self.cli_size == 0:
            raise ValueError("不是 .NET 程序集（没有 CLR 头）")
        self.sections = []
        sec_off = opt + opt_size
        for i in range(self.num_sections):
            o = sec_off + i * 40
            vsize, va, rsize, ptr = struct.unpack_from("<IIII", data, o + 8)
            self.sections.append((va, max(vsize, rsize), ptr, rsize))

    def rva2off(self, rva):
        for va, span, ptr, rsize in self.sections:
            if va <= rva < va + span:
                delta = rva - va
                if delta >= rsize:
                    raise ValueError("RVA 0x%X 落在节的未初始化区域" % rva)
                return ptr + delta
        raise ValueError("RVA 0x%X 不在任何节中" % rva)


class DotNetMeta:
    def __init__(self, pe):
        self.pe = pe
        self.data = pe.data
        self.streams = self._parse_streams()
        self.rows, self.string4, self.blob4 = self._parse_tables_header()
        self.table_off = self._compute_table_offsets()
        self.type_rows = self._read_typedefs()
        self.field_rows = self._read_fields()
        self.method_rows = self._read_methoddefs()

    # ---- 元数据根 / 流 ----
    def _parse_streams(self):
        d = self.data
        cli = self.pe.rva2off(self.pe.cli_rva)
        md_rva = struct.unpack_from("<I", d, cli + 8)[0]
        md = self.pe.rva2off(md_rva)
        if d[md:md + 4] != b"BSJB":
            raise ValueError("元数据签名不是 BSJB")
        ver_len = struct.unpack_from("<I", d, md + 12)[0]
        p = md + 16 + ver_len
        flags, nstreams = struct.unpack_from("<HH", d, p)
        p += 4
        streams = {}
        for _ in range(nstreams):
            off, size = struct.unpack_from("<II", d, p)
            p += 8
            end = d.index(b"\0", p)
            name = d[p:end].decode("ascii", "replace")
            p = end + 1
            p = md + ((p - md + 3) & ~3)   # 名字按 4 字节对齐（相对元数据根）
            streams[name] = (md + off, size)
        return streams

    def _parse_tables_header(self):
        d = self.data
        if "#~" in self.streams:
            t, _ = self.streams["#~"]
            compressed = False
        elif "#-" in self.streams:
            t, _ = self.streams["#-"]
            compressed = True
        else:
            raise ValueError("找不到 #~ 元数据流")
        heap_sizes = d[t + 6]
        valid = struct.unpack_from("<Q", d, t + 8)[0]
        p = t + 24
        rows = {}
        for i in range(64):
            if (valid >> i) & 1:
                rows[i] = struct.unpack_from("<I", d, p)[0]
                p += 4
        if compressed:
            # 未压缩流在行数之后有额外堆大小字段；本游戏是 #~，仅做兼容占位
            pass
        self._tables_data_start = p
        return rows, bool(heap_sizes & 1), bool(heap_sizes & 4)

    def _compute_table_offsets(self):
        r = self.rows
        def idx(t):
            return 4 if r.get(t, 0) >= 0x10000 else 2
        def coded(bits, tables):
            m = max([r.get(t, 0) for t in tables] + [0])
            return 4 if m >= (1 << (16 - bits)) else 2
        s = 4 if self.string4 else 2
        g = s  # GUID 堆大小位与字符串堆大小位无关，但本项目内二者一致；下面单独更稳妥
        heap_sizes_guess = None  # placeholder, replaced below
        # 重新从流头读 GUID 堆大小位（_parse_tables_header 只保存了 string4/blob4）
        t, _ = self.streams.get("#~", self.streams.get("#-", (0, 0)))
        heap_sizes = self.data[t + 6]
        g = 4 if (heap_sizes & 2) else 2
        b = 4 if self.blob4 else 2
        sizes = {}
        sizes[0] = 2 + s + 3 * g                                              # Module
        sizes[1] = coded(2, [0x00, 0x1A, 0x23, 0x01]) + 2 * s                 # TypeRef
        sizes[2] = 4 + 2 * s + coded(2, [0x02, 0x01, 0x1B]) + idx(4) + idx(6)  # TypeDef
        sizes[3] = idx(4)                                                      # FieldPtr
        sizes[4] = 2 + s + b                                                   # Field
        sizes[5] = idx(6)                                                      # MethodPtr
        sizes[6] = 4 + 2 + 2 + s + b + idx(8)                                 # MethodDef
        offs = {}
        cur = self._tables_data_start
        for tno in range(7):
            offs[tno] = cur
            cur += r.get(tno, 0) * sizes[tno]
        self._sizes = sizes
        return offs

    # ---- 堆读取 ----
    def string(self, heap_index):
        base, _ = self.streams["#Strings"]
        end = self.data.index(b"\0", base + heap_index)
        return self.data[base + heap_index:end].decode("utf-8", "replace")

    # ---- 三张表 ----
    def _read_typedefs(self):
        d = self.data
        r = self.rows
        out = []
        if 2 not in r:
            return out
        s = 4 if self.string4 else 2
        idx_f = 4 if r.get(4, 0) >= 0x10000 else 2
        idx_m = 4 if r.get(6, 0) >= 0x10000 else 2
        base = self.table_off[2]
        size = self._sizes[2]
        for i in range(r[2]):
            q = base + i * size
            # Flags(4) Name(s) Namespace(s) Extends(coded2) FieldList(idx_f) MethodList(idx_m)
            p = q + 4
            name_i = struct.unpack_from("<I" if s == 4 else "<H", d, p)[0]; p += s
            ns_i = struct.unpack_from("<I" if s == 4 else "<H", d, p)[0]; p += s
            p += 2  # Extends
            fl = struct.unpack_from("<I" if idx_f == 4 else "<H", d, p)[0]; p += idx_f
            ml = struct.unpack_from("<I" if idx_m == 4 else "<H", d, p)[0]
            out.append({
                "row": i + 1,
                "name": self.string(name_i),
                "namespace": self.string(ns_i),
                "field_list": fl,
                "method_list": ml,
            })
        return out

    def _read_fields(self):
        d = self.data
        r = self.rows
        out = []
        if 4 not in r:
            return out
        s = 4 if self.string4 else 2
        base = self.table_off[4]
        size = self._sizes[4]
        for i in range(r[4]):
            q = base + i * size
            name_i = struct.unpack_from("<I" if s == 4 else "<H", d, q + 2)[0]
            out.append({"row": i + 1, "name": self.string(name_i)})
        return out

    def _read_methoddefs(self):
        d = self.data
        r = self.rows
        out = []
        if 6 not in r:
            return out
        s = 4 if self.string4 else 2
        base = self.table_off[6]
        size = self._sizes[6]
        for i in range(r[6]):
            q = base + i * size
            rva = struct.unpack_from("<I", d, q)[0]
            # RVA(4) ImplFlags(2) Flags(2) Name(s) Signature(blob) ParamList(idx)
            name_i = struct.unpack_from("<I" if s == 4 else "<H", d, q + 8)[0]
            out.append({"row": i + 1, "rva": rva, "name": self.string(name_i)})
        return out


# --------------------------------------------------------------------------- #
# 定位补丁点
# --------------------------------------------------------------------------- #
class PatchSite:
    pass


def locate_site(dll_path):
    with open(dll_path, "rb") as f:
        data = f.read()
    pe = PEFile(data)
    meta = DotNetMeta(pe)

    td = None
    for t in meta.type_rows:
        if t["name"] == TYPE_NAME and t["namespace"] == TYPE_NS:
            td = t
            break
    if td is None:
        # 退化：只按类名匹配
        for t in meta.type_rows:
            if t["name"] == TYPE_NAME:
                td = t
                break
    if td is None:
        raise ValueError("找不到类型 %s.%s（游戏版本可能变化）" % (TYPE_NS, TYPE_NAME))

    # 该类型的字段范围 [field_list, 下一个类型的 field_list)
    order = sorted(meta.type_rows, key=lambda x: x["row"])
    pos = order.index(td)
    f_start = td["field_list"]
    f_end = order[pos + 1]["field_list"] if pos + 1 < len(order) else len(meta.field_rows) + 1
    m_start = td["method_list"]
    m_end = order[pos + 1]["method_list"] if pos + 1 < len(order) else len(meta.method_rows) + 1

    field_row = None
    for fr in range(f_start, f_end):
        if 1 <= fr <= len(meta.field_rows) and meta.field_rows[fr - 1]["name"] == FIELD_NAME:
            field_row = fr
            break
    if field_row is None:
        raise ValueError("在 %s 中找不到字段 %s" % (TYPE_NAME, FIELD_NAME))

    method_row = None
    for mr in range(m_start, m_end):
        if 1 <= mr <= len(meta.method_rows) and meta.method_rows[mr - 1]["name"] == METHOD_NAME:
            method_row = mr
            break
    if method_row is None:
        raise ValueError("在 %s 中找不到方法 %s" % (TYPE_NAME, METHOD_NAME))

    method = meta.method_rows[method_row - 1]
    rva = method["rva"]
    if rva == 0:
        raise ValueError("方法 %s 没有 IL 方法体（RVA=0）" % METHOD_NAME)

    body_off = pe.rva2off(rva)
    hdr = data[body_off]
    if (hdr & 0x3) == 0x2:          # tiny header
        code_size = hdr >> 2
        code_off = body_off + 1
    elif (hdr & 0x3) == 0x3:        # fat header
        code_size = struct.unpack_from("<I", data, body_off + 4)[0]
        code_off = body_off + 12
    else:
        raise ValueError("无法识别的方法头（%02X）" % hdr)
    code = data[code_off:code_off + code_size]

    site = PatchSite()
    site.dll_path = dll_path
    site.data = data
    site.field_token = 0x04000000 | field_row
    site.field_row = field_row
    site.method_row = method_row
    site.method_rva = rva
    site.body_off = body_off
    site.code_off = code_off
    site.code_size = code_size
    site.code = code
    site.method_file_off = code_off + 6   # IL_0006
    site.expected_orig = bytes([0x02, 0x7B]) + struct.pack("<I", site.field_token) + bytes([0x03, 0x6F]) + b"\x00\x00\x00\x00" + b"\x2A"
    return site


def classify(site):
    """返回 ('orig'|'patched'|'unknown', 说明)"""
    c = site.code
    shape = (
        len(c) >= 13
        and c[0] == 0x02 and c[1] == 0x7B
        and struct.unpack_from("<I", c, 2)[0] == site.field_token
        and c[7] == 0x6F
        and c[12] == 0x2A
    )
    if shape and c[6] == ORIG_OP_LDARG1:
        return "orig", "IL 形状匹配（原始版：ldarg.1）"
    if shape and c[6] == PATCHED_OP_LDC_I4_0:
        return "patched", "IL 形状匹配（已补丁：ldc.i4.0）"
    return "unknown", "IL 形状与预期不符：%s" % c.hex(" ")


# --------------------------------------------------------------------------- #
# 路径解析
# --------------------------------------------------------------------------- #
def dll_from_game_arg(arg):
    p = os.path.abspath(arg)
    if os.path.isfile(p):
        if p.lower().endswith(".dll"):
            return p
        p = os.path.dirname(p)
    candidates = [
        os.path.join(p, DLL_REL),
        os.path.join(p, "Managed", "Assembly-CSharp.dll"),
        os.path.join(p, "Assembly-CSharp.dll"),
        os.path.join(os.path.dirname(p), DLL_REL),
    ]
    for c in candidates:
        if os.path.isfile(c):
            return c
    return None


def auto_find_dll():
    here = os.path.dirname(os.path.abspath(__file__))
    bases = [here, os.path.dirname(here), os.path.dirname(os.path.dirname(here))]
    # 1) 工具直接放在游戏根目录或 Data/Managed 里
    for b in bases:
        for rel in (DLL_REL, os.path.join("Managed", "Assembly-CSharp.dll"), "Assembly-CSharp.dll"):
            c = os.path.join(b, rel)
            if os.path.isfile(c):
                return c
    # 2) 工具在游戏目录的兄弟目录（本机默认布局）
    for b in bases:
        for pat in ("The_Desert_Kingdom_Final_*_win", "*/The_Desert_Kingdom_Final_*_win"):
            for game in glob.glob(os.path.join(b, pat)):
                c = os.path.join(game, DLL_REL)
                if os.path.isfile(c):
                    return c
    return None


def ask_dll():
    print("没有自动找到游戏。请把游戏目录（或 The_Desert_Kingdom_*.exe / Assembly-CSharp.dll）拖到这里后回车：")
    try:
        line = input("> ").strip().strip('"')
    except EOFError:
        return None
    if not line:
        return None
    return dll_from_game_arg(line)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def tool_backup_path():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "backup", "Assembly-CSharp.dll.orig.bak")


# --------------------------------------------------------------------------- #
# 命令
# --------------------------------------------------------------------------- #
def cmd_check(dll):
    site = locate_site(dll)
    state, note = classify(site)
    print("DLL: %s" % dll)
    print("SHA256: %s" % sha256_file(dll))
    print("定位: %s.%s.%s  RVA=0x%X  文件偏移(IL_0006)=0x%X" % (TYPE_NS, TYPE_NAME, METHOD_NAME, site.method_rva, site.method_file_off))
    print("方法体(%d 字节): %s" % (site.code_size, site.code.hex(" ")))
    print("状态: %s（%s）" % ({"orig": "原始版", "patched": "已打补丁", "unknown": "未知"}[state], note))
    return 0 if state in ("orig", "patched") else 2


def cmd_apply(dll):
    site = locate_site(dll)
    state, note = classify(site)
    print("DLL: %s" % dll)
    if state == "patched":
        print("已经是补丁后的状态，无需重复打补丁。")
        return 0
    if state == "unknown":
        print("错误：%s" % note)
        print("游戏可能已更新导致方法结构变化，请勿强行写入。请参考《维护说明_给未来的AI.md》。")
        return 2

    # 1) 备份（放在 DLL 旁边 + 工具目录各一份）
    backup = dll + BACKUP_SUFFIX
    if not os.path.exists(backup):
        shutil.copy2(dll, backup)
        print("已备份原文件 -> %s" % backup)
    else:
        print("备份已存在 -> %s" % backup)
    tbak = tool_backup_path()
    os.makedirs(os.path.dirname(tbak), exist_ok=True)
    if not os.path.exists(tbak):
        shutil.copy2(dll, tbak)

    # 2) 只改 1 个字节：ldarg.1(0x03) -> ldc.i4.0(0x16)
    off = site.method_file_off
    data = bytearray(site.data)
    if data[off] != ORIG_OP_LDARG1:
        print("错误：偏移 0x%X 处不是预期的 0x03（实际 0x%02X）" % (off, data[off]))
        return 2
    data[off] = PATCHED_OP_LDC_I4_0
    with open(dll, "wb") as f:
        f.write(data)
    print("已写入补丁：文件偏移 0x%X 处 0x03 -> 0x16" % off)

    # 3) 复核
    site2 = locate_site(dll)
    state2, note2 = classify(site2)
    if state2 != "patched":
        print("错误：写入后复核失败（%s），请用备份还原。" % note2)
        return 3
    print("复核通过：SetMozaicVisible 现在恒为 _mozaic.SetActive(false)")
    print("新 SHA256: %s" % sha256_file(dll))
    print("完成。启动游戏即可；若要还原，运行 还原原版.bat 或 python patch_mozaic.py restore")
    return 0


def cmd_restore(dll):
    backup = dll + BACKUP_SUFFIX
    if not os.path.exists(backup):
        backup = tool_backup_path()
    if not os.path.exists(backup):
        print("找不到备份文件，无法还原。（DLL 旁的 %s 与工具目录 backup/ 都不存在）" % BACKUP_SUFFIX)
        return 2
    shutil.copy2(backup, dll)
    site = locate_site(dll)
    state, note = classify(site)
    print("已从备份还原 -> %s" % dll)
    print("当前状态: %s（%s）" % ({"orig": "原始版", "patched": "已打补丁", "unknown": "未知"}[state], note))
    return 0 if state == "orig" else 2


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser(description="The Desert Kingdom 去马赛克补丁（Assembly-CSharp.dll 单字节 IL 补丁）")
    ap.add_argument("action", choices=["check", "apply", "restore"], help="check=检查状态, apply=打补丁, restore=还原")
    ap.add_argument("--game", help="游戏目录 / exe / Data 目录 / Assembly-CSharp.dll 路径")
    args = ap.parse_args(argv)

    dll = dll_from_game_arg(args.game) if args.game else auto_find_dll()
    if not dll and not args.game:
        dll = ask_dll()
    if not dll:
        print("未找到 Assembly-CSharp.dll。请用 --game 指定游戏目录重试。")
        return 1
    try:
        if args.action == "check":
            return cmd_check(dll)
        if args.action == "apply":
            return cmd_apply(dll)
        return cmd_restore(dll)
    except PermissionError as e:
        print("权限错误：%s\n（如游戏正在运行，请先退出游戏）" % e)
        return 1
    except Exception as e:
        print("错误：%s" % e)
        return 1


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
r"""无人值守重建 v1.5 发布矩阵（67 个工程），失败时自动诊断、修复、重试，最后跑发布预检。

在 scripts/build-v1.5-release.py 之外多做下面几件事，让它可以没人盯着跑完：

  1. 环境自举
     PATH 里没有 JDK 时，把便携 Zulu JDK 17/21/25 下载到 `.dsh-tmp/toolchains/`
     （已存在则跳过；也可以用 WURSTBPLUS_JAVA17/21/25 指向现成的 JDK）。
  2. 沙箱适配（只在用 `.dsh-tmp` 便携 JDK，或 Java 报告目录只读时启用）
     zipfs 只读补丁（tools/build-env/README.md）和 Java 临时目录重定向到 `.dsh-tmp/jtmp`。
     ForgeGradle 7 用的 JDK 8 缺失时从镜像下载（校验 SHA-256）解压进它的缓存。
     另外给所有 JVM 一份"JDK 自带根证书 + Windows 受信任根证书"的合并信任库：本机的
     Kaspersky 会拦截一部分 HTTPS，ForgeGradle 7 的 mavenizer 只认 JDK 自带的根证书。
  3. maven.neoforged.net 连不上时（本机不开代理就是这种情况）
       - 连接超时调成 3 秒，否则每次配置阶段都要空等十分钟；
       - 构建日志里报告"取不到"的 NeoForged 构件，从 BMCLAPI 镜像或本机 Gradle 缓存收进
         `.dsh-tmp/local-maven`，逐个按官方 Gradle Module Metadata 里的 SHA-1 校验，再用
         init 脚本接到官方仓库前面；
       - 应用 NeoForged 插件的工程改为离线解析依赖（缓存里都有），插件自己的下载任务保持联网。
     指定 --proxy 时走代理、用官方仓库，不装上面这些。
     这些设置只在带 WURSTBPLUS_AUTO_BUILD=1 环境变量的 Gradle 调用里生效。
  4. 产物只来自当前的源码。构建前删掉各工程 build/ 下上一次的编译输出、测试结果并清空 Gradle 构建缓存
     （Gradle 重新编译时不清理更早的构建留下的 class，jar 任务又把整个目录打包，源码里早已
     删掉的类就这样回到产物里过）；构建后核对每个产物里没有源码里已经没有的类，也不是旧 jar。
     单元测试因此每次都会真正执行。
  5. 失败自动修复。每轮构建后解析日志：
       编译错误 / 测试失败          不会自己好，直接列为失败，不再重试；
       NeoForm 补丁打不上           反编译结果被不完整的输入污染了，清掉该工程的 NeoGradle 缓存重来；
       产物混入了旧文件             清掉该工程的编译输出和构建缓存重来；
       取不到某个构件               补进 local-maven 再试；
       又去等 maven.neoforged.net   切到本地仓库 + 离线解析；
       JDK 8 的 zipfs 只读          重新给 mavenizer 的 JDK 8 打补丁；
       网络抖动 / 守护进程崩溃      等一会重试。
     某个工程的进程树连续 10 分钟没有 CPU、读写和日志输出，就当作卡死结束并重试
     （mavenizer 下载时连接僵死过）。各工程的启动时间至少错开 10 秒：并行的 ForgeGradle
     工程在配置阶段会改写 Gradle 目录里同一份 Mojang 版本清单，同时启动就会读到半截文件。
  6. 最后调用 release_preflight.py，并写 build/release-v1.5/_auto-build-report.txt。不上传。

用法：
    python scripts/build-v1.5-auto.py                       # 全部 67 个工程
    python scripts/build-v1.5-auto.py NeoForge-1.20.4 ...   # 只构建指定工程
    python scripts/build-v1.5-auto.py --only-missing        # 只构建还没有产物的工程
    python scripts/build-v1.5-auto.py --proxy http://127.0.0.1:7897

Windows 上一般用 scripts\build-v1.5-auto.ps1 启动，它会自己找 Python。
日志：build/release-v1.5-logs/_auto-build.log（总览）和 <工程名>.log（最近一次 Gradle 输出）。
"""
import argparse
import glob
import hashlib
import importlib.util
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = os.path.join(ROOT, '.dsh-tmp')
TOOLCHAINS = os.path.join(TMP, 'toolchains')
BUILD_ENV = os.path.join(ROOT, 'tools', 'build-env')
DIST = os.path.join(ROOT, 'build', 'release-v1.5')
LOGS = os.path.join(ROOT, 'build', 'release-v1.5-logs')
AUTO_LOG = '_auto-build.log'
REPORT = '_auto-build-report.txt'
EXE = '.exe' if os.name == 'nt' else ''
CURL = shutil.which('curl.exe') or shutil.which('curl') or 'curl'

ZULU = {  # 目录名 -> (Azul CDN 上的文件名, java -version 里应出现的版本)
    17: ('zulu17.70.113-ca-jdk17.0.21.0.3-win_x64', '17.0.21'),
    21: ('zulu21.54.109-ca-jdk21.0.13.0.3-win_x64', '21.0.13'),
    25: ('zulu25.38.109-ca-jdk25.0.5.0.3-win_x64', '25.0.5'),
}
JDK_ENV = {17: 'WURSTBPLUS_JAVA17', 21: 'WURSTBPLUS_JAVA21', 25: 'WURSTBPLUS_JAVA25'}
ZIPFS_PATCH = {17: 'zipfs-patch.jar', 21: 'zipfs-patch21.jar', 25: 'zipfs-patch25.jar'}

OFFICIAL = 'https://maven.neoforged.net/releases'
MIRRORS = ['https://mirrors.cernet.edu.cn/bmclapi/', 'https://bmclapi2.bangbang93.com/maven/']
STANDIN = ('net.neoforged.fancymodloader', 'events', '1.0.16')     # 任何镜像都没有这一个
STANDIN_FILE = 'events-1.0.16.jar'
MANIFEST_EDITS = [(b'Build-Number: 1.0.15', b'Build-Number: 1.0.16'),
                  (b'Git-Commit: a43f00e9', b'Git-Commit: 198f30ce')]

JDK8_NAME = 'OpenJDK8U-jdk_x64_windows_hotspot_8u512b09'
JDK8_SHA256 = '20f248ddd600f900cd9b235d50d54cdb27e7b750f140d381176a7612c53663cd'
JDK8_URLS = [
    'https://mirrors.tuna.tsinghua.edu.cn/Adoptium/8/jdk/x64/windows/%s.zip' % JDK8_NAME,
    'https://mirrors.huaweicloud.com/openjdk/8u512b09/%s.zip' % JDK8_NAME,
    'https://github.com/adoptium/temurin8-binaries/releases/download/jdk8u512-b09/%s.zip' % JDK8_NAME,
]

RE_ARTIFACT = re.compile(r"Could not (?:download|find) (\S+) \(([^:\s()]+):([^:\s()]+):([^:\s()]+)\)")
RE_MODULE = re.compile(r"No cached version of ([^:\s()]+):([^:\s()]+):([^:\s()]+) available for offline mode")
RE_PERMANENT = re.compile(
    r"(?m)^(?:e: |error: )|There were failing tests\.|Compilation failed;|Could not find method "
    r"|Could not set unknown property|Cannot get property |A problem occurred evaluating|Script compilation error"
    r"|was not found in any of the following sources|Could not create plugin of type")
RE_PATCH = re.compile(r"Hunk \d+: FAILURE|Rejects saved to:")
RE_NEOFORGED = re.compile(r"maven\.neoforged\.net|Repository .* is disabled due to earlier error")
RE_TRANSIENT = re.compile(
    r"Connection (?:timed out|reset)|Connect to .* failed|Could not (?:GET|HEAD|POST) '|Unexpected end of file"
    r"|daemon disappeared|OutOfMemoryError|Java heap space|Metaspace|Timeout waiting to lock|Failed to obtain lock"
    r"|Lock file .* timed out|MinecraftArtifactFileCacheProvider|Failed to execute stage|Worker execution has failed"
    r"|SSLHandshakeException|PKIX path building failed|MalformedJsonException|Unterminated string")


# ---------------------------------------------------------------- 小工具

_log_lock = threading.Lock()
_log_path = None


def log(msg=''):
    """写一行到控制台和总日志。控制台编码不认识的字符不能让脚本停下来。"""
    line = time.strftime('%H:%M:%S ') + str(msg)
    with _log_lock:
        try:
            print(line, flush=True)
        except (UnicodeEncodeError, OSError):
            try:
                print(line.encode('ascii', 'replace').decode('ascii'), flush=True)
            except OSError:
                pass
        if _log_path:
            with open(_log_path, 'a', encoding='utf-8') as fh:
                fh.write(line + '\n')


def lp(path):
    """Windows 长路径形式：Gradle 缓存里有超过 MAX_PATH 的路径。"""
    p = os.path.abspath(str(path))
    return p if os.name != 'nt' or p.startswith('\\\\?\\') else '\\\\?\\' + p


def plain(path):
    p = str(path)
    return p[4:] if p.startswith('\\\\?\\') else p


def makedirs(path):
    os.makedirs(lp(path), exist_ok=True)


def remove(path):
    """删除文件或目录。杀毒软件常常还握着刚写完的文件，所以重试几次。返回是否删掉了东西。"""
    if not os.path.exists(lp(path)):
        return False
    for attempt in range(6):
        try:
            if os.path.isdir(lp(path)):
                shutil.rmtree(lp(path))
            else:
                os.remove(lp(path))
            return True
        except OSError:
            time.sleep(1.5)
    return False


def rename(src, dst):
    """改名。杀毒软件常常还握着刚写完的目录，所以重试几次。"""
    for attempt in range(40):
        try:
            os.rename(lp(src), lp(dst))
            return True
        except OSError:
            time.sleep(1.5)
    return False


def read_text(path):
    with open(lp(path), encoding='utf-8', errors='replace') as fh:
        return fh.read()


def file_hash(path, algo='sha1'):
    h = hashlib.new(algo)
    with open(lp(path), 'rb') as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def curl(url, dest=None, timeout=900):
    """返回 (返回码, 标准输出, 标准错误)。dest 为 None 时只请求响应头，标准输出是状态码。"""
    cmd = [CURL, '-sS', '-L', '--ssl-no-revoke', '--connect-timeout', '20', '--max-time', str(timeout)]
    cmd += ['-I', '-o', os.devnull, '-w', '%{http_code}'] if dest is None else ['--fail', '-o', plain(dest)]
    cmd.append(url)
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='replace')
        return p.returncode, (p.stdout or '').strip(), (p.stderr or '').strip()
    except OSError as e:
        return 1, '', str(e)


def run(cmd, timeout=600):
    """运行外部命令，不带继承来的 JVM 选项（探测和打补丁的 JVM 不应该吃 zipfs 补丁）。"""
    env = {k: v for k, v in os.environ.items()
           if k not in ('JAVA_TOOL_OPTIONS', '_JAVA_OPTIONS', 'JDK_JAVA_OPTIONS')}
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='replace',
                           timeout=timeout, env=env)
        return p.returncode, p.stdout or '', p.stderr or ''
    except subprocess.TimeoutExpired:
        return -9, '', '超时（%d 秒）：%s' % (timeout, cmd[0])


def load_script(name):
    """按路径加载同目录下的仓库脚本（-I 模式下脚本目录不在 sys.path 里）。"""
    spec = importlib.util.spec_from_file_location(name.replace('-', '_').replace('.py', ''),
                                                  os.path.join(ROOT, 'scripts', name))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def version_tuple(mc):
    return tuple(int(p) for p in mc.split('.'))


def jdk_major_for(mc):
    """与 build-v1.5-release.py 的 jdk_home 同一口径。"""
    if mc in ('1.20.1', '1.20.2', '1.20.3', '1.20.4'):
        return 17
    return 21 if mc.startswith(('1.20', '1.21')) else 25


def zipfs_patch_for(loader, mc, daemon_major):
    """各类工程上实际构建成功过的补丁选择（见 docs/RELEASE-v1.5.2.md 的构建记录）：

    Forge 1.21.3+ / 26.x      无补丁：mavenizer 对 JDK 8 的探测吃不下 --patch-module
    NeoForge 1.20.5 / 1.20.6  无补丁
    NeoForge 1.21+            zipfs-patch21（Gradle 守护进程是 21 或 25 都用它）
    其余                      与守护进程 JDK 同主版本的补丁（补丁里是 JDK 内部类，不能跨主版本）
    """
    v = version_tuple(mc)
    if loader == 'Forge' and v >= (1, 21, 3):
        return None
    if loader == 'NeoForge':
        if mc in ('1.20.5', '1.20.6'):
            return None
        if v >= (1, 21):
            return ZIPFS_PATCH[21]
    return ZIPFS_PATCH.get(daemon_major)


REL = load_script('build-v1.5-release.py')
PREFLIGHT = load_script('release_preflight.py')


# ---------------------------------------------------------------- 1. JDK

def java_exe(home, tool):
    return os.path.join(home, 'bin', tool + EXE)


def java_major(home):
    try:
        for line in read_text(os.path.join(home, 'release')).splitlines():
            if line.startswith('JAVA_VERSION='):
                v = line.split('"')[1]
                return int(v.split('.')[1]) if v.startswith('1.') else int(v.split('.')[0])
    except OSError:
        pass
    return None


def portable_toolchains():
    """.dsh-tmp/toolchains 下所有可用的便携 JDK。"""
    root = os.path.join(TMP, 'toolchains')
    if not os.path.isdir(lp(root)):
        return []
    return sorted(os.path.join(root, name) for name in os.listdir(lp(root))
                  if os.path.isfile(lp(java_exe(os.path.join(root, name), 'java'))))


def resolve_jdk(major):
    """返回 (JDK 目录, 是否 .dsh-tmp 下的便携 JDK)。找不到就下载便携 JDK。"""
    env_dir = os.environ.get(JDK_ENV[major])
    if env_dir and os.path.isfile(java_exe(env_dir, 'java')):
        return env_dir, False
    for c in REL.JDK_FALLBACK[major]:
        if os.path.isfile(java_exe(c, 'java')):
            return c, False
    portable = os.path.join(TOOLCHAINS, ZULU[major][0])
    if os.path.isfile(java_exe(portable, 'java')):
        return portable, True
    return bootstrap_jdk(major, portable), True


def bootstrap_jdk(major, portable):
    name, version = ZULU[major]
    log('  下载便携 JDK %s ...' % name)
    makedirs(TOOLCHAINS)
    archive = os.path.join(TMP, 'downloads', name + '.zip')
    remove(portable)
    rc, out, err = curl('https://cdn.azul.com/zulu/bin/%s.zip' % name, archive, timeout=3600)
    if rc != 0 or not zipfile.is_zipfile(lp(archive)):
        raise SystemExit('JDK %d 下载失败：%s %s' % (major, out, err))
    log('  sha256=%s，解压中 ...' % file_hash(archive, 'sha256'))
    with zipfile.ZipFile(lp(archive)) as z:
        z.extractall(lp(TOOLCHAINS))
    rc, out, err = run([java_exe(portable, 'java'), '-version'])
    if version not in out + err:
        raise SystemExit('解压后的 JDK 版本不对：期望 %s，实际 %s %s' % (version, out.strip(), err.strip()))
    return portable


WRITABLE_PROBE = '''import java.nio.file.*;
public class WritableProbe {
    public static void main(String[] a) throws Exception {
        Path dir = Paths.get(a[0]);
        Path existing = Files.createTempFile(dir, "probe-", ".tmp");
        boolean ok = Files.isWritable(existing) && Files.isWritable(dir.resolve("probe-new.tmp"));
        Files.delete(existing);
        System.out.println(ok ? "writable" : "readonly");
    }
}
'''


def java_reports_readonly(jdk, tmp):
    """沙箱里 Files.isWritable 对所有路径都返回 false，zipfs 因此拒绝写入。"""
    work = os.path.join(TMP, 'auto', 'probe')
    makedirs(work)
    src = os.path.join(work, 'WritableProbe.java')
    with open(src, 'w', encoding='utf-8') as fh:
        fh.write(WRITABLE_PROBE)
    if run([java_exe(jdk, 'javac'), '-d', work, src])[0] != 0:
        log('  可写探测编译失败，按只读处理。')
        return True
    makedirs(tmp)
    rc, out, err = run([java_exe(jdk, 'java'), '-Djava.io.tmpdir=' + tmp, '-cp', work, 'WritableProbe', tmp])
    return 'writable' not in out


# ---------------------------------------------------------------- 2. ForgeGradle 7 的 JDK 8

# 把 ZipFileSystem.checkWritable() 的方法体换成 return（它抛 ReadOnlyFileSystemException），
# 并把类文件版本降到 50 以去掉栈图。目的同 tools/build-env 里的补丁，只是这里的 JVM 是 JDK 8。
JDK8_ZIPFS_PATCHER = r'''import org.objectweb.asm.ClassReader;
import org.objectweb.asm.ClassWriter;
import org.objectweb.asm.Opcodes;
import org.objectweb.asm.tree.ClassNode;
import org.objectweb.asm.tree.InsnNode;
import org.objectweb.asm.tree.MethodNode;
import java.io.InputStream;
import java.nio.file.Files;
import java.nio.file.Paths;
import java.util.zip.ZipFile;
public class PatchZipfs8 {
    // 参数：原版 zipfs.jar，输出改好的 class 文件
    public static void main(String[] a) throws Exception {
        ClassNode cn = new ClassNode();
        try (ZipFile jar = new ZipFile(a[0]);
             InputStream in = jar.getInputStream(jar.getEntry("com/sun/nio/zipfs/ZipFileSystem.class"))) {
            new ClassReader(in).accept(cn, 0);
        }
        boolean found = false;
        for (MethodNode mn : cn.methods) {
            if (mn.name.equals("checkWritable")) {
                mn.instructions.clear();
                mn.instructions.add(new InsnNode(Opcodes.RETURN));
                mn.visitMaxs(0, 1);
                found = true;
            }
        }
        if (!found) throw new IllegalStateException("checkWritable not found");
        cn.version = Opcodes.V1_6;
        ClassWriter cw = new ClassWriter(0);
        cn.accept(cw);
        Files.write(Paths.get(a[1]), cw.toByteArray());
    }
}
'''


def mavenizer_jdk8_home(ctx):
    return os.path.join(ctx.gradle_home, 'caches', 'minecraftforge', 'forgegradle', 'mavenizer', 'caches', JDK8_NAME)


def ensure_mavenizer_jdk8(ctx):
    """mavenizer 自己的 JDK 8 下载地址在本机拿到的是一页错误 XML，所以预先放好带补丁的副本。"""
    home = mavenizer_jdk8_home(ctx)
    zipfs = os.path.join(home, 'jre', 'lib', 'ext', 'zipfs.jar')
    if os.path.isfile(lp(os.path.join(home, '.wurstb-auto-ready'))) and os.path.isfile(lp(zipfs)):
        return
    log('  准备 mavenizer 用的 JDK 8 ...')
    cache = os.path.dirname(home)
    makedirs(cache)
    archive = os.path.join(cache, JDK8_NAME + '.zip')
    good = os.path.isfile(lp(archive)) and file_hash(archive, 'sha256') == JDK8_SHA256
    if not good:
        for url in JDK8_URLS:
            if curl(url, archive, timeout=1800)[0] == 0 and file_hash(archive, 'sha256') == JDK8_SHA256:
                good = True
                break
            remove(archive)
    if not good:
        raise SystemExit('JDK 8 下载失败或 SHA-256 不对（应为 %s）' % JDK8_SHA256)
    if not os.path.isfile(lp(zipfs)):
        # mavenizer 的缓存目录里是去掉压缩包顶层目录之后的内容
        makedirs(home)
        with zipfile.ZipFile(lp(archive)) as z:
            for info in z.infolist():
                parts = info.filename.split('/', 1)
                if len(parts) < 2 or not parts[1]:
                    continue
                target = os.path.join(home, parts[1].replace('/', os.sep))
                if info.is_dir():
                    makedirs(target)
                    continue
                makedirs(os.path.dirname(target))
                with z.open(info) as src, open(lp(target), 'wb') as dst:
                    shutil.copyfileobj(src, dst)
    if ctx.use_patch:
        patch_jdk8_zipfs(ctx)
    with open(lp(os.path.join(home, '.wurstb-auto-ready')), 'w', encoding='utf-8') as fh:
        fh.write('placed by scripts/build-v1.5-auto.py\n')
    log('  JDK 8 就绪：%s' % home)


def repatch_mavenizer_jdk8(ctx):
    """构建里再遇到 JDK 8 的 zipfs 只读：mavenizer 可能重新解压了 JDK 8，把补丁冲掉了。"""
    if os.path.isfile(lp(os.path.join(mavenizer_jdk8_home(ctx), 'jre', 'lib', 'ext', 'zipfs.jar'))):
        patch_jdk8_zipfs(ctx)
    else:
        ensure_mavenizer_jdk8(ctx)


# ---------------------------------------------------------------- 2b. 合并后的 TLS 信任库

# 本机的 Kaspersky 会拦截一部分 Java 进程的 HTTPS，并用它自己的根证书重签
# （"Kaspersky Endpoint Security Personal Root Certificate"）。JDK 只认自带的 cacerts，
# ForgeGradle 7 的 mavenizer 因此在下载 Mojang 的版本清单时握手失败。
# 这里生成一份信任库：各 JDK 自带的根证书 + Windows"受信任的根证书"存储里的全部证书。
# Windows 的证书存储要先用 PowerShell 导出成文件：Java 自带的 MSCAPI 接口在受限账户下读不了它。
TRUST_STORE_BUILDER = r'''import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.security.KeyStore;
import java.security.cert.Certificate;
import java.security.cert.CertificateFactory;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Enumeration;
import java.util.List;

public class MakeTrustStore {
    // 参数：-win <目录> 里是导出的 DER 证书；最后一个参数是输出文件；其余是各 JDK 的 cacerts
    public static void main(String[] a) throws Exception {
        char[] password = "changeit".toCharArray();
        KeyStore out = KeyStore.getInstance("PKCS12");
        out.load(null, password);
        List<Certificate> seen = new ArrayList<Certificate>();
        int jdk = 0, windows = 0;
        List<String> cacerts = new ArrayList<String>(Arrays.asList(a).subList(0, a.length - 1));
        int win = cacerts.indexOf("-win");
        String winDir = null;
        if (win >= 0) {
            winDir = cacerts.get(win + 1);
            cacerts.remove(win + 1);
            cacerts.remove(win);
        }
        for (String path : cacerts) {
            KeyStore store = KeyStore.getInstance(KeyStore.getDefaultType());
            try (InputStream in = new FileInputStream(path)) {
                try {
                    store.load(in, password);
                } catch (IOException e) {
                    try (InputStream again = new FileInputStream(path)) {
                        store.load(again, null);
                    }
                }
            }
            for (Enumeration<String> e = store.aliases(); e.hasMoreElements(); ) {
                Certificate c = store.getCertificate(e.nextElement());
                if (c != null && !seen.contains(c)) {
                    seen.add(c);
                    out.setCertificateEntry("jdk" + (++jdk), c);
                }
            }
        }
        if (winDir != null) {
            File[] files = new File(winDir).listFiles();
            if (files == null) throw new IOException("cannot list " + winDir);
            Arrays.sort(files);
            CertificateFactory factory = CertificateFactory.getInstance("X.509");
            for (File f : files) {
                Certificate c;
                try (InputStream in = new FileInputStream(f)) {
                    c = factory.generateCertificate(in);
                }
                if (!seen.contains(c)) {
                    seen.add(c);
                    out.setCertificateEntry("win" + (++windows), c);
                }
            }
        }
        try (FileOutputStream fo = new FileOutputStream(a[a.length - 1])) {
            out.store(fo, password);
        }
        System.out.println("jdk=" + jdk + " windows=" + windows);
    }
}
'''


def build_trust_store(ctx):
    """返回合并信任库的路径。"""
    work = os.path.join(TMP, 'auto', 'truststore')
    win_dir = os.path.join(work, 'win')
    remove(win_dir)
    makedirs(win_dir)
    script = ("Get-ChildItem Cert:\\LocalMachine\\Root, Cert:\\CurrentUser\\Root -ErrorAction SilentlyContinue | "
              "ForEach-Object { [System.IO.File]::WriteAllBytes((Join-Path '%s' ($_.Thumbprint + '.cer')), $_.RawData) }"
              % win_dir.replace("'", "''"))
    rc, out, err = run(['powershell', '-NoProfile', '-Command', script])
    if rc != 0:
        raise SystemExit('导出 Windows 受信任根证书失败：%s' % err[:300])
    src = os.path.join(work, 'MakeTrustStore.java')
    with open(src, 'w', encoding='utf-8') as fh:
        fh.write(TRUST_STORE_BUILDER)
    builder_jdk = min((h for h in ctx.jdk_homes if java_major(h) >= 11), key=java_major)
    rc, out, err = run([java_exe(builder_jdk, 'javac'), '-encoding', 'UTF-8', '--release', '8', '-d', work, src])
    if rc != 0:
        raise SystemExit('编译信任库生成器失败：%s' % err[:400])
    target = os.path.join(work, 'truststore.p12')
    cacerts = [os.path.join(h, 'lib', 'security', 'cacerts') for h in ctx.jdk_homes]
    rc, out, err = run([java_exe(builder_jdk, 'java'), '-cp', work, 'MakeTrustStore', '-win', win_dir] + cacerts + [target])
    if rc != 0 or not os.path.isfile(lp(target)):
        raise SystemExit('生成信任库失败：%s %s' % (out[:200], err[:400]))
    log('  TLS 信任库：%s（%s）' % (target, out.strip()))
    return target


def patch_jdk8_zipfs(ctx):
    home = mavenizer_jdk8_home(ctx)
    zipfs = os.path.join(home, 'jre', 'lib', 'ext', 'zipfs.jar')
    if not os.path.isfile(lp(zipfs)):
        raise SystemExit('找不到 mavenizer 的 JDK 8：%s' % zipfs)
    asm_base = os.path.join(ctx.gradle_home, 'caches', 'modules-2', 'files-2.1', 'org.ow2.asm')
    version = None
    if os.path.isdir(lp(os.path.join(asm_base, 'asm'))):
        for name in sorted(os.listdir(lp(os.path.join(asm_base, 'asm'))), reverse=True):
            if os.path.isdir(lp(os.path.join(asm_base, 'asm-tree', name))):
                version = name
                break
    if version is None:
        raise SystemExit('Gradle 缓存里没有 ASM（需要 asm 和 asm-tree 同版本），无法生成 JDK 8 的 zipfs 补丁')
    jars = [glob.glob(os.path.join(asm_base, art, version, '*', '%s-%s.jar' % (art, version)))[0]
            for art in ('asm', 'asm-tree')]
    work = os.path.join(TMP, 'auto', 'jdk8patch')
    makedirs(work)
    src = os.path.join(work, 'PatchZipfs8.java')
    with open(src, 'w', encoding='utf-8') as fh:
        fh.write(JDK8_ZIPFS_PATCHER)
    cp = os.pathsep.join(jars)
    rc, out, err = run([java_exe(ctx.helper_jdk, 'javac'), '-cp', cp, '-d', work, src])
    if rc != 0:
        raise SystemExit('编译 JDK 8 zipfs 补丁失败：%s' % err[:400])
    backup = zipfs + '.orig'
    legacy = os.path.join(TMP, 'jdk8-zipfs', 'zipfs-original.jar')     # 早期手工打补丁时留的原版
    if not os.path.isfile(lp(backup)) and os.path.isfile(lp(legacy)):
        shutil.copy2(lp(legacy), lp(backup))
    if not os.path.isfile(lp(backup)):
        shutil.copy2(lp(zipfs), lp(backup))       # 第一次运行时 zipfs.jar 还是原版
    patched_class = os.path.join(work, 'ZipFileSystem.patched.class')
    rc, out, err = run([java_exe(ctx.helper_jdk, 'java'), '-cp', work + os.pathsep + cp,
                        'PatchZipfs8', backup, patched_class])
    if rc != 0:
        raise SystemExit('生成 JDK 8 zipfs 补丁失败：%s' % err[:400])
    with open(lp(patched_class), 'rb') as fh:
        cls = fh.read()
    rebuilt = os.path.join(work, 'zipfs.patched.jar')
    with zipfile.ZipFile(lp(backup)) as zin, zipfile.ZipFile(lp(rebuilt), 'w', zipfile.ZIP_DEFLATED) as zout:
        for info in zin.infolist():
            data = cls if info.filename == 'com/sun/nio/zipfs/ZipFileSystem.class' else zin.read(info)
            zout.writestr(info, data)
    shutil.copy2(lp(rebuilt), lp(zipfs))
    log('  已给 mavenizer 的 JDK 8 打上 zipfs 补丁')


# ---------------------------------------------------------------- 3. Gradle 设置

INIT_OFFLINE = 'zz-wurstb-resolve-offline.init.gradle'
INIT_FALLBACK = 'zz-wurstb-local-neoforged-fallback.init.gradle'
STALE_INIT = ('zz-offline.gradle', 'zz-local-neoforged-fallback.gradle')

INIT_OFFLINE_TEXT = r'''// 由 scripts/build-v1.5-auto.py 生成。只在带 WURSTBPLUS_AUTO_BUILD=1 和
// WURSTBPLUS_RESOLVE_OFFLINE=1 环境变量的构建里生效；不需要时直接删掉这个文件。
//
// maven.neoforged.net 连不上时，Gradle 连"某构件不存在"的缓存记录都要在 24 小时后重新向它
// 确认，超时之后整个仓库就被停用。离线解析直接用缓存，不再发这些请求。
//
// NeoGradle 自己的下载 / 缓存任务把离线开关当作任务输入：一旦变化就重跑，先清掉缓存输出，
// 再因为离线而失败。它们只连 Mojang 的主机，不需要离线，所以这里把它们改回联网。

if (System.getenv('WURSTBPLUS_AUTO_BUILD') == '1' && System.getenv('WURSTBPLUS_RESOLVE_OFFLINE') == '1') {
    gradle.startParameter.offline = true

    gradle.projectsEvaluated {
        gradle.rootProject.allprojects { project ->
            project.tasks.configureEach { task ->
                try {
                    if (task.properties.containsKey('isOffline')) {
                        task.isOffline.set(false)
                    }
                } catch (Exception ignored) {
                    // 属性表不能这样读的任务类型不是下载任务
                }
            }
        }
    }
}
'''

INIT_FALLBACK_TEXT = r'''// 由 scripts/build-v1.5-auto.py 生成。只在带 WURSTBPLUS_AUTO_BUILD=1 环境变量的构建里生效；
// maven.neoforged.net 能连上时直接删掉这个文件。
//
// NeoGradle 把 https://maven.neoforged.net/releases/（"NeoForm Maven"）放在仓库列表第一位，
// 而这个地址在当前网络连不上。local-maven/_provenance.json 里列出的模块改为从本地仓库取：
// 这个仓库只对这些模块生效，插在官方仓库前面。官方仓库能连上时去掉本文件即恢复原状。

import groovy.json.JsonSlurper

if (System.getenv('WURSTBPLUS_AUTO_BUILD') == '1') {
    def localRepo = new File('@@LOCAL_MAVEN@@')
    def provenance = new File(localRepo, '_provenance.json')
    if (provenance.isFile()) {
        def modules = new JsonSlurper().parse(provenance).collect { it.module as String }

        gradle.beforeProject { project ->
            project.repositories.whenObjectAdded { repo ->
                def official = repo.metaClass.respondsTo(repo, 'getUrl') &&
                        repo.url?.toString()?.startsWith('https://maven.neoforged.net/releases')
                if (official) {
                    def at = project.repositories.indexOf(repo)
                    def local = project.repositories.maven { m ->
                        m.name = 'LocalNeoForgedFallback'
                        m.url = localRepo.toURI()
                        m.content { c ->
                            modules.each { gav ->
                                def (g, a, v) = gav.split(':') as List
                                c.includeVersion(g, a, v)
                            }
                        }
                    }
                    project.repositories.remove(local)
                    project.repositories.add(at as int, local)
                }
            }
        }
    }
}
'''


def host_reachable(host, port=443, timeout=5):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def write_gradle_config(ctx, proxy=None):
    """写 GRADLE_USER_HOME/gradle.properties 里由本脚本维护的几行，以及两个 init 脚本。"""
    init_dir = os.path.join(ctx.gradle_home, 'init.d')
    makedirs(init_dir)
    for name in STALE_INIT:
        remove(os.path.join(init_dir, name))
    managed = ('systemProp.http.nonProxyHosts', 'systemProp.org.gradle.internal.http.connectionTimeout',
               'systemProp.http.proxyHost', 'systemProp.http.proxyPort',
               'systemProp.https.proxyHost', 'systemProp.https.proxyPort', 'org.gradle.java.installations.paths')
    path = os.path.join(ctx.gradle_home, 'gradle.properties')
    kept = []
    if os.path.isfile(path):
        kept = [line.rstrip('\n') for line in read_text(path).splitlines(keepends=True)
                if line.strip() and not line.lstrip().startswith('#') and line.split('=', 1)[0].strip() not in managed]
    lines = ['# 下面几行由 scripts/build-v1.5-auto.py 维护，空行之后是原有设置。',
             'systemProp.http.nonProxyHosts=localhost|127.0.0.1']
    if proxy:
        m = re.match(r'(?:http://)?([^:/]+)(?::(\d+))?', proxy)
        host, port = m.group(1), m.group(2) or '80'
        lines += ['systemProp.http.proxyHost=' + host, 'systemProp.http.proxyPort=' + port,
                  'systemProp.https.proxyHost=' + host, 'systemProp.https.proxyPort=' + port]
    elif ctx.mode == 'workaround':
        lines += ['# maven.neoforged.net 不可达：让它尽快失败，而不是每次等满超时。',
                  'systemProp.org.gradle.internal.http.connectionTimeout=3000']
    lines.append('org.gradle.java.installations.paths=' + ','.join(h.replace('\\', '/') for h in ctx.jdk_homes))
    with open(path, 'w', encoding='utf-8', newline='\n') as fh:
        fh.write('\n'.join(lines + ([''] + kept if kept else [])) + '\n')
    with open(os.path.join(init_dir, INIT_OFFLINE), 'w', encoding='utf-8', newline='\n') as fh:
        fh.write(INIT_OFFLINE_TEXT)
    fallback = os.path.join(init_dir, INIT_FALLBACK)
    if ctx.mode == 'workaround':
        with open(fallback, 'w', encoding='utf-8', newline='\n') as fh:
            fh.write(INIT_FALLBACK_TEXT.replace('@@LOCAL_MAVEN@@', ctx.local_maven.replace('\\', '/')))
    else:
        remove(fallback)
    log('Gradle 设置：%s；init 脚本在 %s' % (path, init_dir))


# ---------------------------------------------------------------- 3b. 本地 Maven 仓库

def mirror_fetch(ctx, rel, name):
    """从 BMCLAPI 镜像取一个文件。镜像只缓存别人请求过的文件，取不到返回 None。"""
    makedirs(ctx.mirror_cache)
    dest = os.path.join(ctx.mirror_cache, name)
    for base in MIRRORS:
        time.sleep(1.6)      # bmclapi2 的限速是 15 秒 10 次
        if curl(base + rel, dest, timeout=300)[0] == 0 and os.path.getsize(lp(dest)) > 0:
            return dest
        remove(dest)
    return None


def cached_files(ctx, g, a, v):
    """本机 Gradle 缓存里这个模块的所有文件：文件名 -> [路径...]。"""
    out = {}
    d = os.path.join(ctx.files21, g, a, v)
    if not os.path.isdir(lp(d)):
        return out
    for sub in sorted(os.listdir(lp(d))):
        sd = os.path.join(d, sub)
        if os.path.isdir(lp(sd)):
            for fn in sorted(os.listdir(lp(sd))):
                if not fn.endswith(('.sha1', '.md5', '.sha256', '.sha512', '.asc')):
                    out.setdefault(fn, []).append(os.path.join(sd, fn))
    return out


def module_hashes(ctx, g, a, v):
    """官方 Gradle Module Metadata 里记录的每个构件的 (sha1, size)。源码和 javadoc 包不算。"""
    out = {}
    for path in cached_files(ctx, g, a, v).get('%s-%s.module' % (a, v), []):
        try:
            meta = json.loads(read_text(path))
        except ValueError:
            continue
        for variant in meta.get('variants', []):
            for f in variant.get('files', []):
                name = f.get('name') or ''
                if f.get('sha1') and not name.endswith(('-sources.jar', '-javadoc.jar')):
                    out[name] = (f['sha1'].lower(), f.get('size'))
    return out


def build_events_standin(ctx):
    """events 1.0.16 的替代件：官方 1.0.15 jar，只把清单里带版本号的两项改成 1.0.16 那次构建的值。

    依据：GitHub compare a43f00e9...198f30ce...3447c36d 显示 1.0.15 到 1.0.17 之间 events 模块的
    源码没有改动，官方 1.0.15 和 1.0.17 两个 jar 里每个 class 的 CRC-32 也完全一致。
    """
    crcs = {}
    neighbors = {}
    for ver in ('1.0.15', '1.0.17'):
        name = 'events-%s.jar' % ver
        path = os.path.join(ctx.mirror_cache, name)
        if not os.path.isfile(path):
            path = mirror_fetch(ctx, 'net/neoforged/fancymodloader/events/%s/%s' % (ver, ver), name)
        if not path:
            return None
        neighbors[ver] = path
        with zipfile.ZipFile(lp(path)) as z:
            for info in z.infolist():
                if info.filename != 'META-INF/MANIFEST.MF':
                    crcs.setdefault(info.filename, set()).add(info.CRC)
    if not crcs or any(len(c) != 1 for c in crcs.values()):
        return None
    dest = os.path.join(TMP, 'auto', STANDIN_FILE)
    makedirs(os.path.dirname(dest))
    try:
        with zipfile.ZipFile(lp(neighbors['1.0.15'])) as zin, \
                zipfile.ZipFile(lp(dest), 'w', allowZip64=False) as zout:
            for info in zin.infolist():
                data = zin.read(info)
                if info.filename == 'META-INF/MANIFEST.MF':
                    for old, new in MANIFEST_EDITS:
                        if data.count(old) != 1:
                            return None
                        data = data.replace(old, new)
                entry = zipfile.ZipInfo(info.filename, date_time=(2023, 12, 1, 17, 45, 0))
                entry.compress_type = zipfile.ZIP_DEFLATED
                entry.create_system = info.create_system
                entry.external_attr = info.external_attr
                zout.writestr(entry, data)
    except (OSError, zipfile.BadZipFile):
        return None
    return dest


def artifacts_from_log(text):
    """日志里报告取不到的模块 -> {文件名}。"""
    need = {}
    for m in RE_ARTIFACT.finditer(text):
        need.setdefault(m.group(2, 3, 4), set()).add(m.group(1))
    for m in RE_MODULE.finditer(text):
        need.setdefault(m.group(1, 2, 3), set())
    return need


def merge_need(target, source):
    for gav, names in source.items():
        target.setdefault(gav, set()).update(names)


def modules_from_logs(ctx):
    need = {}
    if os.path.isdir(LOGS):
        for fn in sorted(os.listdir(LOGS)):
            if fn.endswith('.log') and not fn.startswith('_'):
                merge_need(need, artifacts_from_log(read_text(os.path.join(LOGS, fn))))
    return need


def modules_from_userdev(ctx, neo_versions):
    """目标工程用到的 NeoForge userdev 配置里列出的库。它们都发布在官方仓库上。"""
    need = {}
    for ver in sorted(neo_versions):
        pattern = os.path.join(ctx.files21, 'net.neoforged', 'neoforge', ver, '*', 'neoforge-%s-userdev.jar' % ver)
        for ud in glob.glob(pattern):
            try:
                with zipfile.ZipFile(lp(ud)) as z:
                    cfg = json.loads(z.read('config.json'))
            except (OSError, ValueError, KeyError, zipfile.BadZipFile):
                continue
            for lib in cfg.get('libraries', []):
                name = lib['name'] if isinstance(lib, dict) else lib
                g, a, v = name.split('@')[0].split(':')[:3]
                ext = name.rsplit('@', 1)[1] if '@' in name else 'jar'
                need.setdefault((g, a, v), set()).add('%s-%s.%s' % (a, v, ext))
    return need


def build_local_maven(ctx, need):
    """重建 local-maven。模块集合只增不减：Gradle 把缓存条目绑在这个仓库的身份上。

    need: {模块: {必需的文件名}}。返回 (模块数, 仍取不到的模块, 新增的模块)。
    """
    provenance_path = os.path.join(ctx.local_maven, '_provenance.json')
    previous = []
    if os.path.isfile(provenance_path):
        with open(provenance_path, encoding='utf-8') as fh:
            previous = [tuple(e['module'].split(':')) for e in json.load(fh)]
    modules = list(previous)
    for gav in need:
        if gav not in modules:
            modules.append(gav)
    staging = os.path.join(TMP, 'local-maven.new')
    remove(staging)
    makedirs(staging)
    entries, unavailable = [], []
    for g, a, v in modules:
        cached = cached_files(ctx, g, a, v)
        hashes = module_hashes(ctx, g, a, v)
        required = set(need.get((g, a, v), set()))
        rel_dir = '%s/%s/%s/' % (g.replace('.', '/'), a, v)
        chosen, origin = {}, {}
        for name in dict.fromkeys(list(cached) + sorted(required | set(hashes))):
            official = hashes.get(name)
            src = None
            for cand in cached.get(name, []):
                if official is None or file_hash(cand) == official[0]:
                    src = cand
                    break
            if src is None and (name.endswith(('.jar', '.zip')) or name not in cached):
                src = mirror_fetch(ctx, rel_dir + name, name)
                if src is not None and official and \
                        (file_hash(src) != official[0] or os.path.getsize(lp(src)) != official[1]):
                    src = None
            if src is None and (g, a, v) == STANDIN and name == STANDIN_FILE:
                src = build_events_standin(ctx)
                if src:
                    origin[name] = '替代件：官方 1.0.15 jar，清单里的版本值改成 1.0.16 那次构建的值；' \
                                   'class 文件与官方 1.0.15 / 1.0.17 的 jar 一致'
            if src is None:
                # 必需的文件拿不到：整个模块都不放，让它照旧去找后面的仓库
                if name in required or name in hashes or name.endswith('.pom'):
                    chosen = None
                    break
                continue
            chosen[name] = src
            origin.setdefault(name, '官方 Gradle Module Metadata 的 SHA-1 校验通过' if official
                              else '本机 Gradle 缓存里的副本，没有官方校验值可比')
        if not chosen:
            unavailable.append('%s:%s:%s' % (g, a, v))
            continue
        target = os.path.join(staging, g.replace('.', '/'), a, v)
        makedirs(target)
        entry = {'module': '%s:%s:%s' % (g, a, v), 'files': {}}
        for name, src in sorted(chosen.items()):
            digest = file_hash(src)
            shutil.copy2(lp(src), lp(os.path.join(target, name)))
            if name.endswith(('.jar', '.zip')):
                with open(os.path.join(target, name + '.sha1'), 'w', encoding='ascii') as fh:
                    fh.write(digest)
            entry['files'][name] = {'sha1': digest, 'source': origin[name]}
        entries.append(entry)
    with open(lp(os.path.join(staging, '_provenance.json')), 'w', encoding='utf-8') as fh:
        json.dump(entries, fh, indent=2, ensure_ascii=False)
    old = os.path.join(TMP, 'local-maven.old')
    remove(old)
    # 新仓库就位之前先留着旧的
    if os.path.exists(lp(ctx.local_maven)) and not rename(ctx.local_maven, old):
        raise SystemExit('无法替换本地仓库：%s 被占用' % ctx.local_maven)
    if not rename(staging, ctx.local_maven):
        if os.path.exists(lp(old)):
            rename(old, ctx.local_maven)
        raise SystemExit('无法启用新的本地仓库：%s 被占用' % ctx.local_maven)
    remove(old)
    added = ['%s:%s:%s' % gav for gav in need if gav not in previous
             and '%s:%s:%s' % gav not in unavailable]
    return len(entries), unavailable, added


# ---------------------------------------------------------------- 3c. NeoGradle 的前置条件

def read_build_gradle(project_dir):
    path = os.path.join(project_dir, 'build.gradle')
    return read_text(path) if os.path.isfile(path) else ''


def is_neogradle(project_dir):
    """NeoGradle 7（Minecraft 1.20.1–1.20.6 的 NeoForge）。这些工程共用一个 MC 库目录，必须串行。"""
    return 'net.neoforged.gradle.' in read_build_gradle(project_dir)


def is_neoforged(project_dir):
    return 'net.neoforged.' in read_build_gradle(project_dir)


def neo_versions_of(project_dir):
    path = os.path.join(project_dir, 'gradle.properties')
    if os.path.isfile(path):
        for line in read_text(path).splitlines():
            if line.startswith('neo_version='):
                return {line.split('=', 1)[1].strip()}
    return set()


def find_mc_library(ctx, mc, lib, art, extra_roots):
    """给一个 MC 库找一个与官方 SHA-1 相符的来源：本机的 Gradle / ForgeGradle 缓存，或者镜像下载。"""
    parts = lib.get('name', '::').split(':')[:3]
    if len(parts) == 3 and all(parts):
        leaf = os.path.basename(art['path'])
        for root in [ctx.files21] + extra_roots:
            for cand in glob.glob(os.path.join(root, parts[0].replace('.', '/'), parts[1], parts[2], '*', leaf)):
                if file_hash(cand) == art['sha1']:
                    return cand
    urls = [art['url']]
    if art['url'].startswith('https://repo1.maven.org/maven2/'):
        urls += ['https://maven.aliyun.com/repository/public/' + art['path'],
                 'https://maven.aliyun.com/repository/central/' + art['path']]
    urls.append(MIRRORS[1] + art['path'])
    tmp = os.path.join(TMP, 'auto', 'mc-libs', mc, os.path.basename(art['path']))
    makedirs(os.path.dirname(tmp))
    for url in urls:
        if curl(url, tmp, timeout=300)[0] == 0 and file_hash(tmp) == art['sha1']:
            return tmp
        remove(tmp)
    return None


def ensure_mc_libraries(ctx, mc):
    """按版本清单补齐 MC 库。NeoGradle 的"收集库"阶段下载失败不报错，缺库的结果还会被缓存，
    之后反编译出来的源码会丢泛型，NeoForm 的补丁就打不上了。返回补了多少个。

    这些工程共用同一个库目录，前一个版本的步骤可能把后一个版本的库替换掉，
    所以除了开头统一补一次，每个 NeoGradle 工程开建前还要再核对一次。"""
    base = os.path.join(ctx.gradle_home, 'caches', 'minecraft')
    meta_path = os.path.join(base, 'versions', mc, 'metadata.json')
    if not os.path.isfile(meta_path):
        return 0
    with open(meta_path, encoding='utf-8') as fh:
        meta = json.load(fh)
    extra_roots = [os.path.join(ctx.gradle_home, 'caches', 'forge_gradle', 'maven_downloader'),
                   os.path.join(ctx.gradle_home, 'caches', 'minecraftforge', 'forgegradle', 'mavenizer', 'caches', 'maven')]
    missing = []
    for lib in meta.get('libraries', []):
        art = (lib.get('downloads') or {}).get('artifact') or {}
        if not art.get('path') or not art.get('sha1'):
            continue
        dest = os.path.join(base, 'libraries', art['path'].replace('/', os.sep))
        if not (os.path.isfile(lp(dest)) and file_hash(dest) == art['sha1']):
            missing.append((lib, art, dest))
    if not missing:
        return 0
    sources = [None] * len(missing)
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {pool.submit(find_mc_library, ctx, mc, lib, art, extra_roots): i
                   for i, (lib, art, _dest) in enumerate(missing)}
        for f in as_completed(futures):
            sources[futures[f]] = f.result()
    filled = 0
    for (_lib, art, dest), src in zip(missing, sources):
        if src is None:
            log('  ! %s 的 MC 库取不到：%s' % (mc, art['path']))
            continue
        makedirs(os.path.dirname(dest))
        shutil.copy2(lp(src), lp(dest))
        filled += 1
    return filled


def ensure_version_files(ctx, project_dir, mc):
    """NeoGradle 放在工程目录里的 client.jar / server.jar（清缓存之后它可能自己删掉）。"""
    d = os.path.join(project_dir, '.gradle', 'caches', 'minecraft', 'versions', mc)
    meta_path = os.path.join(d, 'metadata.json')
    if not os.path.isfile(meta_path):
        return
    with open(meta_path, encoding='utf-8') as fh:
        meta = json.load(fh)
    for side in ('client', 'server'):
        art = (meta.get('downloads') or {}).get(side) or {}
        dest = os.path.join(d, side + '.jar')
        if not art.get('url') or (os.path.isfile(lp(dest)) and file_hash(dest) == art.get('sha1')):
            continue
        tmp = os.path.join(TMP, 'auto', 'mc-libs', '%s-%s.jar' % (side, mc))
        makedirs(os.path.dirname(tmp))
        if curl(art['url'], tmp, timeout=900)[0] == 0 and file_hash(tmp) == art['sha1']:
            shutil.copy2(lp(tmp), lp(dest))
            log('  已补回 %s' % dest)
        remove(tmp)


def purge_neogradle(ctx, target):
    """清掉可能被不完整输入污染的步骤结果，再把输入补齐。"""
    name, project_dir, _loader, mc = target
    remove(os.path.join(ctx.gradle_home, 'caches', 'ng_execute'))
    remove(os.path.join(ctx.gradle_home, 'caches', 'build-cache-1'))
    for steps in glob.glob(os.path.join(project_dir, 'build', 'neoForm', '*', 'steps')):
        remove(steps)
    ensure_mc_libraries(ctx, mc)
    ensure_version_files(ctx, project_dir, mc)
    log('  已清掉 %s 的 NeoGradle 缓存，并核对过 MC 库' % name)


# ---------------------------------------------------------------- 4. 构建与诊断

def clean_outputs(project_dir):
    """删掉上一次构建留下的输出：编译输出、测试结果、增量编译状态和 build/libs 里的旧 jar。

    Gradle 重新编译时只清理它自己上次生成的 class，不认识更早的构建留下的文件；jar 任务又是
    把整个目录打包。于是源码里早已删掉的类会悄悄回到产物里（ForceOP / CrashChest / Throw 就这样
    进过两个根工程的包）。build/libs 里的旧 jar 一并删掉，免得被当成这次的产物。
    测试结果也要删：重新编译出的测试类与上次逐字节相同时，Gradle 会把 test 任务判为 UP-TO-DATE，
    单元测试就不会在这次构建里真正执行。
    """
    for sub in ('classes', 'resources', 'generated', 'libs',
                os.path.join('tmp', 'compileJava'), os.path.join('tmp', 'test'),
                'test-results', os.path.join('reports', 'tests')):
        remove(os.path.join(project_dir, 'build', sub))


def purge_build_cache(ctx):
    """Gradle 构建缓存里的条目连同目录里的旧文件一起打包过，清掉编译输出后必须让它作废。"""
    remove(os.path.join(ctx.gradle_home, 'caches', 'build-cache-1'))


def orphan_classes(project_dir, jar):
    """产物里没有对应源码的顶层类（包名 net.wurstclient 下）。正常构建应该是空的。"""
    src = os.path.join(project_dir, 'src', 'main', 'java')
    out = []
    with zipfile.ZipFile(lp(jar)) as z:
        for info in z.infolist():
            name = info.filename
            if (name.endswith('.class') and name.startswith('net/wurstclient/')
                    and '$' not in name.rsplit('/', 1)[-1][:-len('.class')]
                    and not os.path.isfile(lp(os.path.join(src, name[:-len('.class')] + '.java')))):
                out.append(name[:-len('.class')].rsplit('/', 1)[-1])
    return out


def kill_tree(pid):
    """结束一次构建的全部进程：gradlew 的 cmd、Gradle 客户端、守护进程和它派生的 JVM。"""
    if os.name == 'nt':
        subprocess.run(['taskkill', '/T', '/F', '/PID', str(pid)], capture_output=True)
    else:
        try:
            os.kill(pid, 9)
        except OSError:
            pass


class StallWatch(threading.Thread):
    """构建卡死检测：整个进程树既不耗 CPU 也没有任何读写，日志也不增长，持续 stall 秒就结束它。

    ForgeGradle 的 mavenizer 这类工具的 HTTP 客户端没有读超时，连接在半路僵死时会永远
    等下去（本机直连 Mojang 的 CDN 出现过）。正常的长任务要么在耗 CPU，要么在读盘、写盘
    或下载。只在 Windows 上工作；取不到进程信息时一律按"有活动"处理。
    """
    SNAPSHOT = (
        "$all = Get-CimInstance Win32_Process; "
        "$ids = New-Object System.Collections.Generic.HashSet[int]; $null = $ids.Add(%d); "
        "do { $added = $false; foreach ($p in $all) { "
        "if ($ids.Contains([int]$p.ParentProcessId) -and -not $ids.Contains([int]$p.ProcessId)) "
        "{ $null = $ids.Add([int]$p.ProcessId); $added = $true } } } while ($added); "
        "$cpu = 0.0; $io = 0.0; $n = 0; "
        "foreach ($p in $all) { if ($ids.Contains([int]$p.ProcessId)) { $n++; "
        "$cpu += ($p.KernelModeTime + $p.UserModeTime) / 1e7; "
        "$io += $p.ReadTransferCount + $p.WriteTransferCount + $p.OtherTransferCount } }; "
        "$c = [cultureinfo]::InvariantCulture; "
        "Write-Output ($n.ToString() + ' ' + $cpu.ToString($c) + ' ' + $io.ToString($c))")

    def __init__(self, pid, log_path, stall_seconds, interval=60):
        super().__init__(daemon=True)
        self.pid, self.log_path, self.stall_seconds, self.interval = pid, log_path, stall_seconds, interval
        self.stalled = False
        self._stop = threading.Event()

    def _activity(self):
        """返回 (进程树的 CPU 秒 + 读写字节数 / 1e6, 日志字节数)；取不到返回 None。"""
        if os.name != 'nt':
            return None
        try:
            p = subprocess.run(['powershell', '-NoProfile', '-Command', self.SNAPSHOT % self.pid],
                               capture_output=True, text=True, timeout=180)
            _n, cpu, io = p.stdout.split()
            size = os.path.getsize(self.log_path) if os.path.exists(self.log_path) else 0
            return float(cpu) + float(io) / 1e6, size
        except (OSError, ValueError, subprocess.SubprocessError):
            return None

    def run(self):
        last = self._activity()
        idle_since = time.time()
        while last is not None and not self._stop.wait(self.interval):
            now = self._activity()
            if now is None:
                return
            if now[0] - last[0] >= 0.5 or now[1] != last[1]:
                idle_since = time.time()
            elif time.time() - idle_since >= self.stall_seconds:
                self.stalled = True
                kill_tree(self.pid)
                return
            last = now

    def stop(self):
        self._stop.set()


_start_lock = threading.Lock()
_next_start = [0.0]


def spaced_start(ctx, seconds):
    """让各工程的启动时间至少相隔 seconds 秒。

    并行构建的 ForgeGradle 工程在配置阶段会刷新 Gradle 目录里同一份 Mojang 版本清单，
    两个同时启动就会有一个读到写了一半的文件（MalformedJsonException）。
    构建本身要跑一两分钟，自然间隔远大于这个值，所以只会影响同时起步的那几个。
    """
    with _start_lock:
        now = time.time()
        slot = max(now, _next_start[0])
        _next_start[0] = slot + seconds
    time.sleep(max(0.0, slot - time.time()))


def build_one(ctx, target, offline):
    """跑一个工程的发布任务，成功时把产物拷到 build/release-v1.5/。"""
    spaced_start(ctx, ctx.start_stagger)
    name, project_dir, loader, mc = target
    home = REL.jdk_home(mc)
    env = {'JAVA_HOME': home, 'GRADLE_USER_HOME': ctx.gradle_home, 'WURSTBPLUS_AUTO_BUILD': '1'}
    if ctx.sandbox:
        env['TMP'] = env['TEMP'] = ctx.jtmp
        options = []
        if ctx.trust_store:
            options += ['-Djavax.net.ssl.trustStore=' + ctx.trust_store, '-Djavax.net.ssl.trustStorePassword=changeit']
        patch = zipfs_patch_for(loader, mc, java_major(home))
        if patch and ctx.use_patch:
            options.append('--patch-module=jdk.zipfs=' + os.path.join(BUILD_ENV, patch))
        options.append('-Djava.io.tmpdir=' + ctx.jtmp)
        env['JAVA_TOOL_OPTIONS'] = ' '.join(options)
    if offline and is_neoforged(project_dir):
        env['WURSTBPLUS_RESOLVE_OFFLINE'] = '1'
    if is_neogradle(project_dir):
        # 这些工程共用一个 MC 库目录：轮到它的时候再核对一次自己的库是否齐全
        ensure_mc_libraries(ctx, mc)
        ensure_version_files(ctx, project_dir, mc)
    makedirs(LOGS)
    log_path = os.path.join(LOGS, name + '.log')
    if os.path.exists(log_path):
        try:
            os.replace(log_path, os.path.join(LOGS, name + '.prev.log'))
        except OSError:
            pass                      # 上一次的日志被占用时就直接覆盖
    cmd = [REL.gradle_command(project_dir), REL.task_for(loader, mc), '--init-script', REL.INIT,
           '--console=plain', '--no-configuration-cache']
    start = time.time()
    timed_out = False
    with open(log_path, 'w', encoding='utf-8', errors='replace') as fh:
        proc = subprocess.Popen(cmd, cwd=project_dir, stdout=fh, stderr=subprocess.STDOUT,
                                env={**os.environ, **env})
        watch = StallWatch(proc.pid, log_path, ctx.stall_timeout)
        if ctx.stall_timeout > 0:
            watch.start()
        try:
            rc = proc.wait(timeout=ctx.build_timeout)
        except subprocess.TimeoutExpired:
            rc, timed_out = -9, True
        finally:
            watch.stop()
    if timed_out or watch.stalled:
        kill_tree(proc.pid)               # 不留残余的 JVM
        watch.join(30)
    result = {'name': name, 'target': target, 'elapsed': time.time() - start, 'log': log_path,
              'ok': False, 'detail': ''}
    if timed_out:
        result['detail'] = '超过 %d 秒，已终止' % ctx.build_timeout
        return result
    if watch.stalled:
        result['detail'] = '停滞 %d 秒（进程树没有 CPU、读写和日志输出），已终止' % ctx.stall_timeout
        return result
    if rc != 0:
        result['detail'] = 'gradle rc=%d，见 %s.log' % (rc, name)
        return result
    jar = REL.find_jar(project_dir, loader, mc)
    if not jar:
        result['detail'] = '构建成功但找不到产物 jar'
        return result
    if os.path.getmtime(jar) < start - 5:
        result['detail'] = '产物不是这次构建生成的：%s' % os.path.basename(jar)
        return result
    orphans = orphan_classes(project_dir, jar)
    if orphans:
        result['detail'] = '产物里有 %d 个源码里已经没有的类：%s' % (len(orphans), '、'.join(orphans[:6]))
        return result
    makedirs(DIST)
    dest = os.path.join(DIST, REL.asset_name(os.path.basename(jar)))
    shutil.copy2(jar, dest)
    result.update(ok=True, jar=dest, detail='%s (%.1f MB)' % (os.path.basename(dest), os.path.getsize(dest) / 1e6))
    return result


def run_pass(ctx, targets, offline, jobs):
    """NeoGradle 工程串行成一条线，其余工程按 jobs 并行成另一条线，两条线同时进行。

    每个工程一结束就记一行（失败的顺便诊断，结果放在 kind / note 里），不用等整轮跑完。
    """
    def announce(r):
        if r['ok']:
            log('  OK   %-18s %5.0fs  %s' % (r['name'], r['elapsed'], r['detail']))
        else:
            r['kind'], r['note'] = diagnose(r, offline)
            log('  FAIL %-18s %5.0fs  %s' % (r['name'], r['elapsed'], r['note']))

    def lane(items):
        out = []
        for t in items:
            r = build_one(ctx, t, offline)
            announce(r)
            out.append(r)
        return out

    others = [t for t in targets if not is_neogradle(t[1])]
    neograds = [t for t in targets if is_neogradle(t[1])]
    results = []
    with ThreadPoolExecutor(max_workers=jobs + 1) as pool:
        ng = pool.submit(lane, neograds)
        futures = [pool.submit(build_one, ctx, t, offline) for t in others]
        for f in as_completed(futures):
            r = f.result()
            announce(r)
            results.append(r)
        results.extend(ng.result())
    return results


def diagnose(result, offline):
    """读一次失败的日志，判断该怎么修。返回 (类别, 说明)。"""
    if '已终止' in result['detail']:
        return 'transient', result['detail']
    if '找不到产物' in result['detail']:
        return 'permanent', result['detail']
    if '不是这次构建' in result['detail'] or '源码里已经没有' in result['detail']:
        return 'stale', result['detail']
    text = read_text(result['log'])
    m = re.search(r"Execution failed for task '([^']+)'", text)
    task = m.group(1) if m else '?'
    if RE_PERMANENT.search(text):
        first = next(line.strip() for line in text.splitlines() if RE_PERMANENT.search(line))
        return 'permanent', '%s：%s' % (task, first[:170])
    if 'ReadOnlyFileSystemException' in text:
        return 'jdk8', '%s：JDK 8 的 zipfs 只读' % task
    if RE_PATCH.search(text):
        return 'patch', '%s：NeoForm 补丁打不上' % task
    missing = artifacts_from_log(text)
    if missing:
        return 'artifact', '%s：取不到 %s' % (task, '、'.join(
            sorted({f for names in missing.values() for f in names} | {'%s:%s:%s' % gav for gav in missing})[:4]))
    if not offline and RE_NEOFORGED.search(text):
        return 'offline', '%s：又在等 maven.neoforged.net' % task
    hit = RE_TRANSIENT.search(text)
    if hit:
        return 'transient', '%s：%s' % (task, hit.group(0))
    cause = re.search(r">\s+(?!Run with|Get more help)(.+)", text[text.find('* What went wrong:'):]) \
        if '* What went wrong:' in text else None
    return 'unknown', '%s：%s' % (task, cause.group(1).strip()[:170] if cause else '日志里没有原因')


# ---------------------------------------------------------------- 主流程

def main():
    global _log_path
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('only', nargs='*', help='只构建这些工程（如 Forge-1.21.5）')
    ap.add_argument('--only-missing', action='store_true', help='只构建 build/release-v1.5 里还没有产物的工程')
    ap.add_argument('--jobs', type=int, default=2, help='并行数（默认 2；NeoGradle 工程另成一条串行线）')
    ap.add_argument('--max-passes', type=int, default=6, help='最多构建几轮（默认 6）')
    ap.add_argument('--max-attempts', type=int, default=4, help='单个工程最多构建几次（默认 4）')
    ap.add_argument('--timeout', type=int, default=5400, help='单个工程一次构建的超时秒数（默认 90 分钟）')
    ap.add_argument('--stall-timeout', type=int, default=600,
                    help='进程树连续多少秒没有 CPU、读写和日志输出就视为卡死并重试（默认 600；0 为不检测）')
    ap.add_argument('--tag', default='v1.5.2', help='发布预检用的标签（默认 v1.5.2）')
    ap.add_argument('--proxy', help='走这个 HTTP 代理并用官方仓库，例如 http://127.0.0.1:7897')
    ap.add_argument('--no-zipfs-patch', action='store_true', help='不装 zipfs 补丁')
    ap.add_argument('--jdk-trust-store', action='store_true',
                    help='HTTPS 只信任 JDK 自带的根证书，不并入 Windows 的受信任根证书')
    ap.add_argument('--keep-outputs', action='store_true',
                    help='保留上一次的编译输出和构建缓存（更快，但旧 class 文件可能混进产物）')
    ap.add_argument('--no-preflight', action='store_true', help='构建完不做发布预检')
    ap.add_argument('--prepare-only', action='store_true', help='只准备环境，不构建')
    ap.add_argument('--plan', action='store_true', help='只打印计划')
    args = ap.parse_args()

    all_projects = REL.projects()
    known = {p[0] for p in all_projects}
    unknown = sorted(set(args.only) - known)
    if unknown:
        raise SystemExit('未知工程：%s' % '、'.join(unknown))
    targets = [p for p in all_projects if not args.only or p[0] in args.only]
    prefix = 'WurstB+.Plus-%s-' % args.tag[1:]
    if args.only_missing:
        have = set(os.listdir(DIST)) if os.path.isdir(DIST) else set()
        targets = [p for p in targets if prefix + p[0] + '.jar' not in have]
    full_matrix = len(targets) == len(all_projects)

    makedirs(LOGS)
    _log_path = os.path.join(LOGS, AUTO_LOG)
    if hasattr(sys.stdout, 'reconfigure'):     # 重定向到文件时用 UTF-8，否则中文按控制台代码页输出
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    log('===== 自动构建：%d / %d 个工程%s =====' % (
        len(targets), len(all_projects), '（完整矩阵）' if full_matrix else ''))
    if args.plan:
        for name, d, loader, mc in targets:
            log('  %-18s %-9s task=%-9s jdk=%d' % (name, loader, REL.task_for(loader, mc), jdk_major_for(mc)))
        return 0
    if not targets:
        log('没有需要构建的工程。')
        return 0

    started = time.time()
    ctx = SimpleNamespace(build_timeout=args.timeout, stall_timeout=args.stall_timeout,
                          start_stagger=10, jdk_homes=[])
    ctx.local_maven = os.path.join(TMP, 'local-maven')
    ctx.mirror_cache = os.path.join(TMP, 'mirror-check')
    ctx.jtmp = os.path.join(TMP, 'jtmp')

    # ---- 1. JDK
    majors = {jdk_major_for(mc) for _n, _d, _l, mc in targets}
    # ForgeGradle 7 的 mavenizer 自己要跑在 JDK 25 上，与工程用的工具链是哪一版无关
    if any(loader == 'Forge' and version_tuple(mc) >= (1, 21, 3) for _n, _d, loader, mc in targets):
        majors.add(25)
    portable = False
    for major in sorted(majors):
        home, was_portable = resolve_jdk(major)
        if java_major(home) != major:
            raise SystemExit('Java %d 的目录不对：%s' % (major, home))
        os.environ[JDK_ENV[major]] = home
        ctx.jdk_homes.append(home)
        portable = portable or was_portable
        log('Java %d：%s' % (major, home))
    # 机器上已有的其它 JDK 也告诉 Gradle：加载器插件可能按工具链规格另外要一个版本
    for major in JDK_ENV:
        home = os.environ.get(JDK_ENV[major])
        if home and home not in ctx.jdk_homes and os.path.isfile(lp(java_exe(home, 'java'))):
            ctx.jdk_homes.append(home)
    ctx.jdk_homes = sorted(set(ctx.jdk_homes) | set(portable_toolchains()))
    ctx.helper_jdk = min((h for h in ctx.jdk_homes if java_major(h) >= 11), key=java_major)
    ctx.sandbox = portable or java_reports_readonly(ctx.helper_jdk, ctx.jtmp)
    ctx.use_patch = ctx.sandbox and not args.no_zipfs_patch
    if ctx.sandbox:
        makedirs(ctx.jtmp)
        log('沙箱环境：%s' % ('zipfs 补丁 + 临时目录重定向' if ctx.use_patch else '仅临时目录重定向'))
    ctx.trust_store = None
    if ctx.sandbox and os.name == 'nt' and not args.jdk_trust_store:
        try:
            ctx.trust_store = build_trust_store(ctx)
        except SystemExit as e:      # 没有合并信任库时只是可能被本机的安全软件拦截 HTTPS，先继续
            log('  ! %s' % e)

    # ---- 2. Gradle 目录与网络模式
    if os.environ.get('GRADLE_USER_HOME'):
        ctx.gradle_home = os.environ['GRADLE_USER_HOME']
    elif portable or os.path.isdir(os.path.join(TMP, 'gradle-home')):
        ctx.gradle_home = os.path.join(TMP, 'gradle-home')
    else:
        ctx.gradle_home = os.path.join(os.path.expanduser('~'), '.gradle')
    os.environ['GRADLE_USER_HOME'] = ctx.gradle_home
    ctx.files21 = os.path.join(ctx.gradle_home, 'caches', 'modules-2', 'files-2.1')
    if args.proxy:
        ctx.mode = 'proxy'
        log('网络：走代理 %s，使用官方仓库。' % args.proxy)
    elif host_reachable('maven.neoforged.net'):
        ctx.mode = 'direct'
        log('网络：maven.neoforged.net 可以直连，使用官方仓库。')
    else:
        ctx.mode = 'workaround'
        log('网络：maven.neoforged.net 连不上，改用本地仓库 + 离线解析。')
    write_gradle_config(ctx, args.proxy)

    # ---- 3. 前置条件
    need = modules_from_logs(ctx)
    neo_versions = set()
    for name, project_dir, _loader, mc in targets:
        if not is_neogradle(project_dir):
            continue
        filled = ensure_mc_libraries(ctx, mc)
        if filled:
            log('  %s：按官方清单补了 %d 个 MC 库' % (name, filled))
        ensure_version_files(ctx, project_dir, mc)
        neo_versions |= neo_versions_of(project_dir)
    merge_need(need, modules_from_userdev(ctx, neo_versions))
    if ctx.mode == 'workaround':
        count, unavailable, _added = build_local_maven(ctx, need)
        log('本地仓库：%d 个模块%s' % (count, ('；取不到：' + '、'.join(unavailable)) if unavailable else ''))
        if not count:
            log('  注意：Gradle 缓存里还没有任何 NeoForged 构件，NeoForge 工程大概率会失败；'
                '打开代理后加 --proxy 重跑。')
    if ctx.sandbox and any(loader == 'Forge' and version_tuple(mc) >= (1, 21, 3)
                           for _n, _d, loader, mc in targets):
        try:
            ensure_mavenizer_jdk8(ctx)
        except SystemExit as e:       # JDK 8 已经在用、只是这次没法重新打补丁时，先继续构建
            log('  ! %s' % e)
    if args.prepare_only:
        log('环境准备完毕（%d 秒）。' % (time.time() - started))
        return 0
    if not args.keep_outputs:
        for _name, project_dir, _loader, _mc in targets:
            clean_outputs(project_dir)
        purge_build_cache(ctx)
        log('已清掉各工程上一次的编译输出和 Gradle 构建缓存：产物只可能来自当前的源码。')

    # ---- 4. 构建循环
    state = {t[0]: {'attempts': 0, 'fixed': False, 'last': None} for t in targets}
    pending = list(targets)
    given_up = {}
    offline = ctx.mode == 'workaround'
    for pass_no in range(1, args.max_passes + 1):
        if not pending:
            break
        log('----- 第 %d 轮：%d 个工程 -----' % (pass_no, len(pending)))
        for r in run_pass(ctx, pending, offline, args.jobs):
            s = state[r['name']]
            s['attempts'] += 1
            s['last'] = r
        failed = [state[t[0]]['last'] for t in pending if not state[t[0]]['last']['ok']]
        pending = []
        if not failed:
            break
        retry, missing_now = [], {}
        for r in failed:
            s = state[r['name']]
            kind, note = r['kind'], r['note']
            if kind == 'permanent':
                given_up[r['name']] = note
            elif s['attempts'] >= args.max_attempts:
                given_up[r['name']] = '%s（已构建 %d 次）' % (note, s['attempts'])
            elif kind == 'artifact':
                merge_need(missing_now, artifacts_from_log(read_text(r['log'])))
                retry.append(r)
            elif kind == 'offline':
                if ctx.mode == 'proxy':
                    given_up[r['name']] = note + '（代理模式下仍然如此）'
                else:
                    retry.append(r)
            elif kind == 'stale':
                if s['fixed']:
                    given_up[r['name']] = note + '（清理后重新构建仍然如此）'
                else:
                    s['fixed'] = True
                    clean_outputs(r['target'][1])
                    purge_build_cache(ctx)
                    retry.append(r)
            elif kind in ('patch', 'jdk8'):
                if s['fixed']:
                    given_up[r['name']] = note + '（修复过一次仍然如此）'
                else:
                    s['fixed'] = True
                    try:
                        if kind == 'patch':
                            purge_neogradle(ctx, r['target'])
                        else:
                            repatch_mavenizer_jdk8(ctx)
                        retry.append(r)
                    except SystemExit as e:
                        given_up[r['name']] = note + '（修复失败：%s）' % e
            elif kind == 'unknown' and s['attempts'] >= 2:
                given_up[r['name']] = note + '（原因不明，重试没有用）'
            else:
                retry.append(r)
        if retry and ctx.mode != 'workaround':
            ctx.mode = 'workaround'
            write_gradle_config(ctx)
            offline = True
            log('  官方仓库取不到构件：切到本地仓库 + 离线解析。')
        if missing_now:
            merge_need(need, missing_now)
            count, unavailable, added = build_local_maven(ctx, need)
            log('  本地仓库：%d 个模块，新增 %d 个%s' % (
                count, len(added), ('；取不到：' + '、'.join(unavailable)) if unavailable else ''))
            still = [r for r in retry if r['kind'] == 'artifact' and
                     all('%s:%s:%s' % gav in unavailable for gav in artifacts_from_log(read_text(r['log'])))]
            for r in still:
                given_up[r['name']] = r['note'] + '（镜像和缓存里都没有；开代理后加 --proxy 重跑）'
        pending = [r['target'] for r in retry if r['name'] not in given_up]
        log('  本轮之后：待重试 %d 个，放弃 %d 个。' % (len(pending), len(given_up)))
        if pending:
            time.sleep(15)
    for name, note in sorted(given_up.items()):
        log('  放弃 %-18s %s' % (name, note))
    for t in targets:
        r = state[t[0]]['last']
        if r and not r['ok'] and r.get('kind') == 'stale':
            # 目录里留着一份已知混入旧文件的产物，比没有更糟
            bad = os.path.join(DIST, prefix + t[0] + '.jar')
            if remove(bad):
                log('  已删除混有旧文件的产物：%s' % os.path.basename(bad))

    # ---- 5. 汇总与预检
    report = []
    ok = 0
    for t in targets:
        r = state[t[0]]['last']
        if r and r['ok']:
            ok += 1
            report.append('OK     %-18s %s  sha256=%s' % (t[0], r['detail'], file_hash(r['jar'], 'sha256')))
        else:
            report.append('FAIL   %-18s %s' % (t[0], given_up.get(t[0], (r or {}).get('detail', '没有构建'))))
    errors = []
    if ok == len(targets) and not args.no_preflight:
        errors = PREFLIGHT.check(Path(ROOT), Path(DIST), args.tag, None if full_matrix else [t[0] for t in targets])
        for e in errors:
            report.append('预检   ' + e)
    if ok < len(targets):
        report.append('预检   有工程失败，没有做发布预检。')
    report.append('合计   %d / %d 个工程成功，%d 个预检问题，用时 %.0f 分钟。' % (
        ok, len(targets), len(errors), (time.time() - started) / 60))
    makedirs(DIST)
    with open(os.path.join(DIST, REPORT), 'w', encoding='utf-8', newline='\n') as fh:
        fh.write('\n'.join(report) + '\n')
    for line in report:
        log(line)
    log('报告：%s' % os.path.join(DIST, REPORT))
    return 0 if ok == len(targets) and not errors else 1


if __name__ == '__main__':
    sys.exit(main())

# WorkBuddy Manager —— Python 解释器解析（供其他脚本 dot-source 使用）
# 预置运行时（.runtime\python，随安装包分发）优先；uv 建的虚拟环境（.venv）兜底。

# 禁止用户级 site-packages 覆盖预置运行时的依赖（issue #268）：
# 用户目录里旧版 typing_extensions 等包会排在 .runtime 前面，首次运行自检
# 直接 ImportError。所有 dot-source 本文件的启动/更新脚本都继承这个设置。
$env:PYTHONNOUSERSITE = '1'

function Get-WbPython {
    param([Parameter(Mandatory = $true)][string]$Root)
    foreach ($rel in @('.runtime\python\python.exe', '.venv\Scripts\python.exe')) {
        $path = Join-Path $Root $rel
        if (Test-Path -LiteralPath $path -PathType Leaf) {
            return (Get-Item -LiteralPath $path).FullName
        }
    }
    return $null
}

function Set-WbPythonEnvironment {
    param([Parameter(Mandatory = $true)][string]$Python)
    # 网关在管理端之前启动。它的定时任务读取 WB2A_PYTHON，缺省会在 PATH
    # 找 python3（Windows 上常常没有，或命中商店占位程序）。只接受显式指定
    # 且存在的本地 exe 绝对路径，其他情况直接复用本次选中的项目解释器。
    $configured = "$env:WB2A_PYTHON".Trim()
    if ($configured -match '^[A-Za-z]:[\\/].+\.exe$' -and
        (Test-Path -LiteralPath $configured -PathType Leaf)) {
        $env:WB2A_PYTHON = $configured
    } else {
        $env:WB2A_PYTHON = $Python
    }
    # 网关脚本与管理端都需要 UTF-8（中文 Windows 默认 GBK）。
    $env:PYTHONUTF8 = '1'
    $env:PYTHONIOENCODING = 'utf-8'
}

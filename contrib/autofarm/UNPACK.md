# 源码分片说明

通过 GitHub API 提交单文件时内容体积受限，因此三个较大的源码文件
（`wb_autofarm.py`、`autofarm_ui.py`、`test_wb_autofarm.py`）以 **xz + base64 分片**
（`autofarm_big.tar.xz.b64.part00..04`）存放，其余文件（README / run_manager.py /
docker-compose.example.yml / unpack.sh）为明文。

在 `contrib/autofarm/` 目录下执行：

```bash
bash unpack.sh
```

即可校验 SHA-256 并还原三个源码文件，之后运行测试：

```bash
WBM_SRC=/path/to/workbuddy-manager /tmp/wbmvenv/bin/python -m unittest contrib.autofarm.test_wb_autofarm -v
```

sha256(autofarm_big.tar.xz) = `d64c1b561bea829977bd86a32559531d34d5981b65c2890787cef47d0fec526f`

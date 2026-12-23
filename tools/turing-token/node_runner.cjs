'use strict';

const fs = require('node:fs');

const sdkDir = process.argv[2];
const tokenPath = process.argv[3];
const timeoutMs = Number(process.argv[4] || 15000);
const statusPath = process.argv[5];
const startDelayMs = Number(process.argv[6] || 2500);

const channelId = Number(process.env.TURING_CHANNEL_ID || 400111);
const productName = process.env.TURING_PRODUCT_NAME || 'WorkBuddy AI';
const productVersion = process.env.TURING_PRODUCT_VERSION || '5.12.5';

function writeStatus(status) {
    if (!statusPath) return;
    try {
        fs.writeFileSync(statusPath, JSON.stringify(status), 'utf8');
    } catch (_) {
        // 状态文件写失败时，Python 侧会通过 token 文件是否存在判断失败。
    }
}

let sdk;
try {
    sdk = require(sdkDir);
} catch (error) {
    writeStatus({ok: false, error: `load SDK failed: ${error && error.message ? error.message : String(error)}`});
    process.exit(1);
}

if (!sdk.isSupported()) {
    writeStatus({ok: false, error: sdk.getLoadError() || 'Turing SDK native binding unavailable'});
    process.exit(1);
}

try {
    sdk.configure(channelId, productName, productVersion);
} catch (error) {
    writeStatus({ok: false, error: `configure failed: ${error && error.message ? error.message : String(error)}`});
    process.exit(1);
}

// 先把就绪状态落盘：Linux/Wine 侧靠它定位 node.exe 的 Linux PID，
// 然后在等待窗口内安装 bcrypt hook。
writeStatus({ok: true, stage: 'ready', pid: process.pid});

// 给 Frida 足够的时间完成脚本注入与 bcrypt hook 安装。
setTimeout(async () => {
    try {
        const token = await sdk.fetchDeviceToken({
            usingCachedMessage: false,
            includesOutdatedMessage: true,
            includesDeviceInfo: true,
            timeoutMs,
        });
        if (typeof token !== 'string' || !token.startsWith('v3:')) {
            throw new Error(`unexpected token shape: ${String(token).slice(0, 16)}`);
        }
        fs.writeFileSync(tokenPath, token, 'utf8');
        writeStatus({ok: true, stage: 'ok', token_length: token.length, token_prefix: token.slice(0, 12)});
        setTimeout(() => process.exit(0), 300);
    } catch (error) {
        const message = error && error.message ? error.message : String(error);
        writeStatus({ok: false, stage: 'error', error: message});
        setTimeout(() => process.exit(1), 300);
    }
}, startDelayMs);

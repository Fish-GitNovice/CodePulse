# 桌面安装包签名

[发布工作流](../.github/workflows/release.yml) 在推送 `v*` 标签或手动选择相应标签时执行正式签名。正式发布依赖 Windows 和 macOS 两个构建任务都成功。任一端缺少必要配置、签名检查失败或公证未通过，流程会停止。

## 发布环境

在仓库中创建 `release-signing` 环境，限定可部署的版本标签和审批人。签名凭据只放在这个环境的 Secrets 中。非发布分支的手动构建使用 `build-preview` 环境，不需要签名凭据。预览版 Windows 安装包没有正式签名，macOS 应用使用临时签名，流程不会发布 GitHub Release。

| 平台 | 类型 | 名称 | 用途 |
| --- | --- | --- | --- |
| Windows | Secret | `WINDOWS_PFX_BASE64` | 含代码签名私钥的 PFX 文件，以标准 Base64 编码 |
| Windows | Secret | `WINDOWS_PFX_PASSWORD` | PFX 密码 |
| Windows | Variable | `WINDOWS_TIMESTAMP_URL` | 签名服务商提供的 Authenticode 时间戳服务地址 |
| macOS | Secret | `MAC_CERT_BASE64` | 含 Developer ID Application 私钥的 P12 文件，以标准 Base64 编码 |
| macOS | Secret | `MAC_CERT_PASSWORD` | P12 密码 |
| macOS | Variable | `MAC_IDENTITY` | Developer ID Application 证书的完整签名身份，包含团队标识 |
| macOS | Secret | `NOTARY_KEY_BASE64` | 用于公证的 App Store Connect 团队 API 密钥文件，以标准 Base64 编码 |
| macOS | Variable | `NOTARY_KEY_ID` | 公证密钥的 Key ID |
| macOS | Variable | `NOTARY_ISSUER` | 公证密钥的 Issuer ID |

Base64 仅改变文件表示方式。不要把私钥、口令或它们的编码结果写入仓库、构建产物或日志。当前 Windows 流程需要可在运行器中加载的 PFX。若签名服务只支持硬件密钥或远程签名，需要先对接相应服务。

## 验收标准

- Windows 先签应用，再构建安装包并签名。两次都要通过签名状态、签名者证书指纹和时间戳检查。
- macOS 使用临时钥匙串导入签名身份。构建后核对应用及嵌套组件的签名和签名身份。磁盘映像另行签名，公证返回 `Accepted` 后附加并校验凭据。
- 两端都成功后，发布任务从最终安装包生成 `SHA256SUMS.txt`，再上传安装包与摘要。

本地语法和离线测试无法确认真实证书、时间戳服务或公证服务的可用性。首次正式使用时请核对受保护环境、签名身份和构建日志。

# CodePulse × Magpie 适配插件

让 [Magpie](https://usemagpie.ai) 的 Agents 页识别并管理 CodePulse：在 Magpie 里给 CodePulse 选模型，CodePulse 通过 Magpie 网关发起请求。

## 安装

1. 打开 Magpie → **插件（Plugins）** → 添加插件 / 「已有想装的?」
2. 选择**本目录**（`packaging/magpie-plugin`，不是项目根目录），点击安装。

Magpie 会就地加载这个文件夹，Agents 页随即出现 **CodePulse** 一行（检测依据：`codepulse` 命令在 PATH 上，或 `~/.codepulse` 目录存在）。

## 使用

1. 在 Magpie 的 Agents 页给 CodePulse 选一个模型；
2. 重启 CodePulse，在模型菜单里选择 **Magpie** 这一项。

## 工作原理

- CodePulse 的模型配置（`~/.codepulse/config.yaml` 或项目的 `.codepulse/config.yaml`）里 `providers` 是 YAML 列表，Magpie 的点分路径写入只能改标量键，写不进去；
- 所以插件让 Magpie 改写独立的小文件 `~/.codepulse/magpie.yaml`：

  ```yaml
  model: deepseek/deepseek-chat
  base_url: http://127.0.0.1:3425/v1
  api_key: magpie-codepulse
  ```

- CodePulse 加载应用配置时会读取这个文件，在模型列表末尾追加名为 `magpie` 的 provider（`src/codepulse/config.py` 的 `_apply_magpie_overlay`）；在 Magpie 里断开或清除模型后，该 provider 自动消失。
- 如果只通过 CLI 设置过模型（`magpie codepulse <model>`），`base_url` / `api_key` 可能尚未写入，CodePulse 会回落到默认网关地址 `http://127.0.0.1:3425/v1` 与密钥 `magpie-codepulse`；在 Magpie 桌面端 Agents 页连接后会用 Magpie 实际下发的值。

## 卸载

在 Magpie 插件页移除本插件，或执行 `magpie plugin rm <本目录>`。

# 本地媒体去重

Windows 图片与视频去重工具，当前版本 **1.1.1**。使用 React、TypeScript、Tailwind CSS 和 Radix UI 构建深色界面，通过 pywebview / WebView2 连接 Python 比较引擎。

本地使用请参见[运行源码](#运行源码)。如需用 `build.ps1` 构建单文件 EXE，请参见[测试与打包](#测试与打包)。

## 功能

- 支持文件夹内去重、单个文件对比文件夹、两个文件夹互相对比。
- 图片支持相似度匹配和可选的裁剪比较；视频通过多帧比较识别相似内容。
- 照片和视频各保存一个基准文件夹，三个模式共享路径。
- 展示重复分组、并排预览和建议保留的文件，支持手动勾选。
- 扫描后分别展示基准和对比来源的媒体数量（按当前媒体类型及子文件夹选项统计）；路径和选项支持手动折叠，开始扫描时自动收起。
- 确认清理后将文件移入系统回收站。
- 扫描跳过子目录中的联接点和符号链接。文件夹数量按文件名统计，同一文件的多个硬链接只比较一次。清理只移走勾选的路径，若仍有其他硬链接则需要重扫；合并不会将扫描范围内的硬链接复制成独立副本。
- 合并结束后自动展开选项；成功、错误、警告提示分别采用绿色勾选、红色叉号、黄色警告图标。
- 保留网页内嵌标题栏，原生窗口样式、八方向缩放、Snap 和 Windows 11 圆角统一隔离在 `photo_deduplicator/native_frame.py`，不使用原生绘制替换网页外观。
- 单图、单视频或文件夹对比扫描确认无重复且无读取错误后，可点击“合并到基准”，将所选基准文件或对比文件夹中当前类型的媒体移入基准文件夹；遵循子文件夹选项、保留目录结构，同名文件自动改名。清理完全部重复项后可直接合并，无需重扫；清理失败的重复项继续显示，扫描后文件被外部修改或存在未读取文件时仍需重新确认。
- 使用 `settings.yml` 保存路径和选项，所有媒体均在本机处理。

## 运行源码

需要 Windows、Python 3.12、Node.js 20.19+（或 22.12+），以及 Microsoft Edge WebView2 Runtime。

在项目目录运行：

```powershell
python -m venv .venv312
.\.venv312\Scripts\python.exe -m pip install -r requirements-lock.txt -r requirements-build.txt
npm ci --prefix frontend
npm run build --prefix frontend
.\.venv312\Scripts\python.exe run.py
```

完成首次构建后，也可以双击 `start.bat` 启动。设置文件首次保存时自动生成，图片和视频的选项分别记录。

## 测试与打包

```powershell
npm run typecheck --prefix frontend
.\.venv312\Scripts\python.exe -m unittest discover -s tests -v
.\build.ps1
```

前端启用 TypeScript 严格检查，设置、扫描结果及桌面桥接接口都有类型定义。`typecheck` 也检查 `frontend/type-tests` 中的接口约束；`npm run build` 会先检查类型再编译前端。

构建脚本会检查类型、编译前端、运行测试，再将单文件 EXE 输出到项目上一级的 `release` 目录；可以通过 `-Destination` 指定输出路径。发布版无需安装 Python 或 Node.js，需要系统具备 WebView2 Runtime，设置保存在 EXE 同目录。

## 目录

```text
frontend/src/                  React / TypeScript 界面及桥接类型
frontend/type-tests/           TypeScript 接口约束检查
photo_deduplicator/engine.py    图片和视频比较引擎
photo_deduplicator/desktop.py   扫描、预览及桌面桥接
photo_deduplicator/settings.py  YAML 设置
photo_deduplicator/native_frame.py Windows 原生窗口交互
tests/                        自动化测试
```

`.gitignore` 基于 [Toptal gitignore](https://www.toptal.com/developers/gitignore/) 的 Python、Node、Windows 和 Visual Studio Code 模板生成，并补充了项目设置、虚拟环境与前端编译产物规则。

## 许可证

Copyright (c) 2026 Poker-sang

本项目的原创代码采用 [GNU 通用公共许可证第 3 版](LICENSE)（仅限第 3 版，`GPL-3.0-only`）。

第三方组件各自遵循其原有许可证。

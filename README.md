# 个人菜谱库（Recipes）

跨菜系、可迭代的个人菜谱库，按菜品形态单轴分卷（不套用西餐上菜顺序，中西日融合通用），配套无依赖的离线交互浏览页与 GitHub Pages 在线版本。

- **在线浏览（搜索 / 筛选 / 份量缩放 / 待排菜单 / 试做反馈）**：[https://patpat9.github.io/recipes/](https://patpat9.github.io/recipes/)
- **完整菜谱索引表**：[index.md](index.md)
- **通用厨房手册（比例 / 设备基准 / 采购参考）**：[playbook.md](playbook.md)
- **历史菜单与整桌复盘**：[menus/2026.md](menus/2026.md)

## 目录结构

| 文件 / 目录 | 说明 |
| --- | --- |
| [cold.md](cold.md) | 冷菜 / 凉拌 / 渍物 / 沙拉 |
| [hot.md](hot.md) | 热菜（不分前菜 / 主菜 / 配菜） |
| [soups.md](soups.md) | 汤羹 / 炖汤 |
| [staples.md](staples.md) | 主食 / 面点 / 烘焙 |
| [sauces.md](sauces.md) | 可复用基础酱汁 / 料汁 / 高汤 / 腌料 |
| [desserts.md](desserts.md) | 甜品 / 饮品 |
| [menus/](menus/2026.md) | 按年份归档的整桌菜单、采购清单与复盘记录 |
| [playbook.md](playbook.md) | 跨菜系通用技巧、黄金比例与设备经验 |
| [build.py](build.py) | 自动同步各文件目录（TOC）、生成 `index.md` / `index.html` 并推送至 GitHub |
| [index.md](index.md) / [index.html](index.html) | 自动生成文件（勿手改） |

## 维护规范

- **单一数据源**：所有菜谱正文只维护在分类 `.md` 文件中；菜单通过相对链接引用，不重复抄写步骤。
- **温度单位**：全库统一使用华氏度（`°F`）。
- **状态与迭代**：`draft`（未试做） / `testing`（调参中） / `locked`（已定型）。每次试做反馈后直接更新正文最佳实践、版本号与底部的「迭代日志」。
- **历史菜单只增不改**：`menus/` 中的时间线与用量记录保持为当次真实发生情况；下次改进直接落实到对应菜谱正文、并入该菜单「本场复盘」或沉淀到 `playbook.md`。
- **分卷扩容**：任一分类文件超过约 25-30 道菜时升格为子目录，按「主料 / 核心基材」拆分。

## 本地构建与同步

依赖：Python 3（纯标准库，无第三方包）。

```bash
# 同步 TOC、生成 index.md 与 index.html，并自动 git add / commit / push
python build.py

# 仅本地构建，不推送
python build.py --no-push
```

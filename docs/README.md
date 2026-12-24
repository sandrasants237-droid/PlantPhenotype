# PlantPhenotype | 公开技术样例

**同一片叶子多拍几次，应该改变整组植株的平均值吗？**

假设第一株有两片小叶。第一片拍了两次，面积分别为 4 和 8 cm²；第二片只拍一次，面积为 18 cm²。另一株只有一片小叶，面积为 20 cm²。

| 统计单位 | 计算结果 | 它回答的问题 |
| :--- | :--- | :--- |
| 照片 | (4 + 8 + 18 + 20) ÷ 4 = **12.5 cm²** | 每张照片上的面积平均是多少？ |
| 小叶 | (6 + 18 + 20) ÷ 3 ≈ **14.67 cm²** | 每片叶子的面积平均是多少？ |
| 植株 | (12 + 20) ÷ 2 = **16 cm²** | 每株先算叶片均值，再让两株权重相同，结果是多少？ |

三个数值回答不同的问题。对于需要按植株比较的实验，直接按照片计算会让拍摄次数多的植株占更大权重。[统计模块](../src/plantphenotype_project/analytics.py)区分拍摄、样品与植株；[可运行的例子](../tests/test_project_analytics.py)用合成数据检查上述结果，还测试了样品身份不一致、漏拍与补拍。

## 代码导读

| 技术问题 | 对应实现 |
| :--- | :--- |
| 手机照片旋转或缩放后，屏幕上点选的位置是否仍与原图一致？ | [方向处理](../src/plantphenotype_image/image_io.py) · [坐标往返](../src/plantphenotype_workbench/controller.py) · [图像导入说明](image_import.md) |
| 模糊、弱边界和高光如何提示复核？ | [图像诊断](../src/plantphenotype_image/quality.py) · [合成图像](../examples/images) |
| 不同手机拍摄的样品不完全重合时，如何配对比较？ | [跨设备差值和植株级重采样](../src/plantphenotype_research/analysis.py) · [配对测试](../tests/test_research.py) |
| 如何避免拍得更多的靶标主导误差统计？ | [等权误差与重复性](../src/plantphenotype_validation/analysis.py) · [几何靶标生成](../src/plantphenotype_validation/targets.py) |
| 如何识别缺失值、单位冲突和异常记录？ | [数据约束](../src/plantphenotype/contracts.py) · [交换格式](data_schema) |
| 同一张原图重复导入或导入中断，会不会多出一个样品？ | [SQLite 事务、图像去重与样品身份](../src/plantphenotype_project/store.py) · [模拟中断测试](../tests/test_project_analytics.py) |
| 文件能解压是否意味着里面的内容没有改变？ | [逐项核验文件清单](../src/plantphenotype_portable/package.py) · [内容一致性测试](../tests/test_portable.py) |

## 运行公开测试

在仓库根目录用 Windows PowerShell 执行。建议使用独立的 Python 3.12 环境，避免本机同名包影响结果。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install Pillow==13.0.0 numpy==2.3.5 reportlab==4.4.9 pypdf==6.21.4
.\.venv\Scripts\python.exe -I -B -X utf8 -c "import sys, unittest;sys.path.insert(0,'src');unittest.main(module=None, argv=['unittest','discover','-s','tests'])"
```

这是一组可单独测试的源码节选，不含完整应用、测量内核、原始研究数据或发布流程。部分模块与测试只保留可独立运行的部分。请只在临时数据库中使用示例，不要载入实际研究项目。示例均为合成数据，方向测试图中的设备信息与零坐标为测试占位值。测试结果不代表实物测量精度。公开展示不授予开源许可。

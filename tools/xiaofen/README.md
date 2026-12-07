# 晓芬今天吃什么

无需账号或地图Key的选餐工具。固定在昆明中交金地中央公园18号院，内置115家人工核对的小店，支持1、2、3、5公里、品类和预算筛选，随机选店、收藏、近3天避重复、自添店铺和吃过记录。默认3公里内110家，5公里内115家。保持原有38家店的ID，已有收藏和记录继续使用。

## 数据与页面

2026年12月7日依据百度地图公开周边搜索页面人工补充77家，来源和页码见 `curated-restaurants.json`。排除超过5公里、单纯饮品甜点、棋牌私宴及地址与距离疑似不符的结果。不是周边全量或实时数据，距离与参考人均采用地图当时显示值。营业与实际路线请在地图核对。

清单内嵌于HTML，不需要构建、网络API或实名认证即可筛选抽签。页面仅显示简短的收录数量，详细说明在“数据说明”中。照片原图不进入页面和Git，收藏、记录、自添店铺仍保存在本机浏览器。

此前的高德服务端代码保留供日后可选接入，当前页面不发起高德请求，也不等待Key配置。服务端源代码和私有配置不可通过HTTP下载。

## 检查

运行 `node tools/xiaofen/check.cjs` 和 `python -m unittest discover -s tools/xiaofen -p test_server.py -v`。检查条目唯一性、5公里边界、预算、历史记录和无网络API的初始化；浏览器验证筛选、抽签、收藏刷新保存和手机布局。

## 发布

先提交并推送源代码，再从该提交用 `git archive` 打包，在 `tools/xiaofen/REVISION` 写入完整提交号。通过已登录云终端上传，核对SHA-256后解包。执行 `sudo python3 tools/xiaofen/release.py stage PUSHED_COMMIT`，验收测试域名后对同一提交执行 `promote`。

正式地址：https://jubianbian.com/xiaofen/

测试地址：https://test.jubianbian.com/xiaofen/

发布在现有私有Docker网络中启动独立服务，只增加 `/xiaofen/` 路由；校验并备份配置后热加载，失败恢复路由。发布记录和备份位于服务器 `/opt/xiaofen/`。

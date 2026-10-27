AIOS部署模式：

模式1：本地内核模式

	机器A集成

		AUM（**Agent User Machine**：用户与代理交互的界面）

		ADM（**Agent Developer Machine**：开发者用来编写、调试、测试代理的开发环境）

		ARM（**Agent Runner Machine**：真正执行代理任务的计算环境，需要消耗算力）

	机器B仅作为 AHM(**Agent Hub Machine**：中央服务器，提供代理的发布、下载、共享，是代理资源的分发中心)


模式2：远程内核模式

		机器A：ADM、ARM

		机器B：AUM

		机器C：AHM

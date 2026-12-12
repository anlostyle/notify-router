export const PAGES = {
  dashboard: ['运行概览', '系统看板', '查看通知服务的运行状态与近期投递表现'],
  channels: ['通知管理', '通知渠道', '管理企业微信、Telegram、Webhook 等消息出口'],
  routes: ['通知管理', '通知路由', '为每个推送来源分配入口 ID，并把消息分发到一个或多个渠道'],
  templates: ['通知管理', '通知模板', '统一管理不同服务的消息格式并实时预览'],
  monitors: ['服务中心', '监控中心', '集中查看服务、主机、容器与备份的当前状态和事件'],
  tasks: ['服务中心', '任务中心', '查看定时任务、系统任务及每次执行结果'],
  plugins: ['应用与插件', '插件管理', '管理插件商店、运行能力和第三方服务集成'],
  deliveries: ['运行状态', '投递历史', '追踪每一次发送、失败原因与重试状态'],
  logs: ['运行状态', '系统日志', '查看当前进程最近的运行日志'],
  settings: ['系统管理', '系统设置', '管理站点信息、安全参数、运行环境与界面外观'],
}

export const DELIVERY_BATCH_SIZE = 30

export const CHANNEL_TYPES = {
  qywx: {
    label: '企业微信', short: '企',
    fields: [
      ['server_url', 'API 服务器地址', 'url', 'https://qyapi.weixin.qq.com', '支持填写自建可信 IP 代理地址'],
      ['corpid', '企业 ID', 'text', '', '企业微信管理后台的 CorpID'],
      ['agentid', '应用 AgentID', 'text', '', '企业微信自建应用的 AgentID'],
      ['corpsecret', '应用 Secret', 'password', '', '以明文保存和显示'],
      ['touser', '接收成员', 'text', '@all', '多个成员使用 | 分隔，@all 表示全部成员'],
      ['is_news', '优先使用 News 消息', 'checkbox', true, '包含图片或链接时发送 News 卡片'],
    ],
  },
  bark: { label: 'Bark', short: 'B', fields: [['push_url', '推送地址', 'url', '', '包含设备 Key 的完整 Bark 地址']] },
  telegram: { label: 'Telegram', short: 'TG', fields: [['bot_token', 'Bot Token', 'password'], ['chat_id', 'Chat ID', 'text']] },
  discord: { label: 'Discord', short: 'D', fields: [['webhook_url', 'Webhook 地址', 'password']] },
  dingtalk: { label: '钉钉', short: '钉', fields: [['access_token', 'Access Token', 'password'], ['webhook_url', 'Webhook 地址（可选）', 'password']] },
  pushdeer: { label: 'PushDeer', short: 'PD', fields: [['server_url', '服务器地址', 'url', 'https://api2.pushdeer.com/message/push'], ['push_key', 'Push Key', 'password']] },
  feishu: { label: '飞书', short: '飞', fields: [['app_id', 'App ID', 'text'], ['app_secret', 'App Secret', 'password'], ['receive_id', '接收目标 ID', 'text'], ['receive_id_type', '目标类型', 'select', 'open_id', '', [['open_id', 'Open ID'], ['user_id', 'User ID'], ['chat_id', 'Chat ID']]]] },
  serverchan3: { label: 'Server酱', short: 'S', fields: [['send_key', 'SendKey', 'password'], ['server_url', '服务器地址（可选）', 'url']] },
  email: { label: '邮件', short: '邮', fields: [['smtp_host', 'SMTP 服务器', 'text'], ['smtp_port', 'SMTP 端口', 'number', 465], ['username', '用户名', 'text'], ['password', '密码', 'password'], ['from_email', '发件地址', 'email'], ['to_email', '收件地址', 'email']] },
  webhook: { label: 'Webhook', short: 'W', fields: [['url', 'Webhook 地址', 'url']] },
}

export const DEFAULT_TEMPLATE_TYPE = 'default'

export const TEMPLATE_EVENT_GROUPS = [
  {
    label: '默认',
    values: [[DEFAULT_TEMPLATE_TYPE, '默认']],
  },
  {
    label: 'Emby',
    values: [
      ['Emby.PlaybackStart', '播放开始'],
      ['Emby.PlaybackEnd', '播放停止'],
      ['Emby.LibraryNewMovie', '电影入库'],
      ['Emby.LibraryNewSeries', '剧集入库'],
      ['Emby.PlaybackPause', '暂停播放'],
      ['Emby.PlaybackUnpause', '恢复播放'],
      ['Emby.LibraryNewAudio', '音乐入库'],
      ['Emby.LibraryDeleted', '删除媒体'],
      ['Emby.UserAuthenticated', '登录成功'],
      ['Emby.UserAuthenticationFailed', '登录失败'],
      ['Emby.PluginInstalled', '插件安装'],
      ['Emby.PluginUninstalled', '插件卸载'],
      ['Emby.IntroskipUpdate', '片头标记更新'],
      ['Emby.ItemMarkedPlayed', '标记已播放'],
      ['Emby.ItemMarkedUnplayed', '标记未播放'],
      ['Emby.ItemRated', '评分/收藏'],
      ['Emby.SystemStartup', '服务启动'],
      ['Emby.SystemUpdateAvailable', '新版本可用'],
    ],
  },
  {
    label: 'PVE',
    values: [
      ['PVE.Backup', '备份任务'],
      ['PVE.Pruning', '精简任务'],
      ['PVE.Garbage', '垃圾回收'],
    ],
  },
  {
    label: 'Watchtower',
    values: [
      ['Watchtower.Update', '镜像更新'],
      ['Watchtower.Start', '启动事件'],
      ['Watchtower.Error', '错误事件'],
    ],
  },
]

export const PALETTES = [
  ['靛蓝', '#4f46e5', '#3730a3'], ['海蓝', '#2563eb', '#1d4ed8'],
  ['青色', '#0891b2', '#0e7490'], ['翡翠', '#059669', '#047857'],
  ['琥珀', '#d97706', '#b45309'], ['珊瑚', '#ea580c', '#c2410c'],
  ['玫红', '#e11d48', '#be123c'], ['紫罗兰', '#7c3aed', '#6d28d9'],
  ['洋红', '#c026d3', '#a21caf'], ['蓝灰', '#64748b', '#475569'],
]

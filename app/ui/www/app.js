/* oxctl 前端逻辑：纯原生 JS，无外部依赖、不加载任何外部资源 */
/* SPDX-License-Identifier: GPL-3.0-or-later */
(function () {
  'use strict';

  var base = location.pathname.slice(-1) === '/' ? location.pathname : location.pathname + '/';
  var S = {
    state: null,
    token: localStorage.getItem('oxctl_token') || '',
    logsUnit: null,
    ws: null,
    wsRetry: 0,
    reloadTimer: null,
    tplCurrent: null,
    modeWarned: false,
    upgrading: false,
    upgradeDownloading: false
  };

  var TAB_META = {
    dashboard: ['仪表板', '本机环境与运行状态'],
    templates: ['应用模板', '部署与更新常用软件'],
    apps: ['应用管理', '管理注入应用、托管服务与系统单元'],
    guard: ['系统控制', '外联拦截模式与分组'],
    about: ['关于', '版本、更新与审计日志']
  };

  var GUARD_MODE_LABELS = { off: '禁用', hosts: 'Hosts', firewall: 'Firewall' };

  function $(id) { return document.getElementById(id); }
  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  // ---------- 主题：跟随fnOS（宿主 body[theme-mode]），否则跟随系统 ----------
  function detectDark() {
    var q = location.search || '';
    if (/[?&]theme=dark/.test(q)) return true;
    if (/[?&]theme=light/.test(q)) return false;
    try {
      var p = (window.parent && window.parent !== window) ? window.parent : null;
      if (p && p.document && p.document.body) {
        var m = p.document.body.getAttribute('theme-mode');
        if (m === 'dark') return true;
        if (m === 'light') return false;
      }
    } catch (e) { /* 跨域宿主忽略 */ }
    try {
      if (window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches) return true;
    } catch (e) { /* ignore */ }
    return false;
  }
  function applyTheme() {
    document.documentElement.setAttribute('data-theme', detectDark() ? 'dark' : 'light');
  }
  applyTheme();
  setInterval(applyTheme, 2000);

  // ---------- 免责声明 ----------
  var DISC_KEY = 'oxctl_disclaimer_v1';
  var discHideTimer = 0;
  function showDisclaimer() {
    var m = $('disc-modal');
    if (!m) return;
    clearTimeout(discHideTimer);
    m.classList.remove('closing');
    m.classList.add('show');
    m.setAttribute('aria-hidden', 'false');
    setTimeout(function () { if ($('disc-ok')) $('disc-ok').focus(); }, 30);
  }
  function closeDisclaimer() {
    var m = $('disc-modal');
    if (!m || !m.classList.contains('show') || m.classList.contains('closing')) return;
    m.classList.add('closing');
    m.setAttribute('aria-hidden', 'true');
    try { localStorage.setItem(DISC_KEY, '1'); } catch (e) { /* ignore */ }
    discHideTimer = setTimeout(function () {
      m.classList.remove('show', 'closing');
    }, 130);
  }
  function initDisclaimer() {
    try { if (!localStorage.getItem(DISC_KEY)) showDisclaimer(); }
    catch (e) { showDisclaimer(); }
  }

  function toast(msg, type, ms) {
    var t = document.createElement('div');
    t.className = 'toast ' + (type || '');
    t.textContent = msg;
    $('toast').appendChild(t);
    setTimeout(function () {
      t.classList.add('out');
      setTimeout(function () { t.remove(); }, 360);
    }, ms || 2000);
  }
  function showErr(e) { toast(String((e && e.message) || e), 'err'); }
  // 空状态 / 异常状态插画：直接引用 fnOS 同源静态资源 /assets/（不打包进仓库）
  // 注意：文件名带内容哈希，fnOS 前端升级后哈希变化时需同步更新此处；浅/深色按 data-theme 切换。
  var FN_ILL = {
    nodata: { light: '/assets/NoDataLight-CVVKLaiK-CVVKLaiK.svg', dark: '/assets/NoDataDark-ByuJ4E1m-ByuJ4E1m.svg' },
    collect: { light: '/assets/NoCollectLight-DYK50VRY-DYK50VRY.svg', dark: '/assets/NoCollectDark-CGUvtE_V-CGUvtE_V.svg' },
    failed: { light: '/assets/LoadFailedLight-F_oHW3fw-F_oHW3fw.png', dark: '/assets/LoadFailedDark-CQkqR8cb-CQkqR8cb.png' }
  };
  function emptyIll(kind, html) {
    var k = FN_ILL[kind] ? kind : 'nodata';
    return '<div class="empty empty-ill">' +
      '<img class="ill ill-light" src="' + FN_ILL[k].light + '" alt="" width="132" height="132">' +
      '<img class="ill ill-dark" src="' + FN_ILL[k].dark + '" alt="" width="132" height="132">' +
      '<div class="empty-text">' + html + '</div></div>';
  }

  async function api(path, opt) {
    opt = opt || {};
    var h = { 'X-Oxctl-Actor': 'ui' };
    if (opt.body !== undefined) h['Content-Type'] = 'application/json';
    if (S.token) h['X-Oxctl-Token'] = S.token;
    var r;
    try {
      r = await fetch(base + path, {
        method: opt.method || 'GET', headers: h,
        body: opt.body !== undefined ? JSON.stringify(opt.body) : undefined
      });
    } catch (err) {
      throw new Error('无法连接 oxctl 服务：' + err.message);
    }
    var d = {};
    try { d = await r.json(); } catch (err) { /* ignore */ }
    if (r.status === 401) { $('tok').classList.add('show'); throw new Error('需要访问令牌'); }
    if (!r.ok || d.ok === false) throw new Error(d.error || ('HTTP ' + r.status));
    return d;
  }

  // ---------- 工具 ----------
  function fmtUptime(sec) {
    sec = Number(sec) || 0;
    var d = Math.floor(sec / 86400), h = Math.floor((sec % 86400) / 3600), m = Math.floor((sec % 3600) / 60);
    if (d > 0) return d + '<small>天</small>';
    if (h > 0) return h + '<small>小时</small>';
    return m + '<small>分钟</small>';
  }
  function stKind(st) {
    if (!st || !st.exists) return 'missing';
    if (st.active === 'active' || st.active === 'reloading') return 'running';
    if (st.active === 'failed') return 'failed';
    if (st.active === 'activating' || st.active === 'deactivating') return 'pending';
    return 'stopped';
  }
  function stLabel(st) {
    if (!st || !st.exists) return 'missing';
    return st.active + (st.sub && st.sub !== st.active ? ' / ' + st.sub : '');
  }

  // ---------- 渲染 ----------
  function setWsStatus(st) {
    var el = $('d-ws');
    if (!el) return;
    if (st === 'open') el.innerHTML = '<span class="dot green"></span>已连接 · WebSocket';
    else if (st === 'connecting') el.innerHTML = '<span class="dot amber"></span>连接中';
    else el.innerHTML = '<span class="dot red"></span>重连中';
  }

  function renderDashboard() {
    var s = S.state, sys = s.system || {}, st = s.stats || {};
    function num(v) { return (v === null || v === undefined) ? '—' : String(v); }
    $('d-systemd').textContent = num(st.systemd_services);
    $('d-managed').textContent = num(st.oxctl_managed);
    $('d-compose').textContent = num(st.docker_compose);
    $('d-native').textContent = num(st.native_apps);
    $('d-trim').textContent = sys.trim_version || '—';
    $('d-kernel').textContent = sys.kernel || '—';
    $('d-os').textContent = sys.os || '—';
  }

  function appIsRunning(a) {
    if (!a.unit && !a.docker) return true;
    return (a.status || {}).active === 'active';
  }

  function renderHeader() {
    var s = S.state;
    var apps = s.apps || [];
    var svcRunning = s.services.filter(function (v) { return (v.status || {}).active === 'active'; }).length;
    var managed = s.services.filter(function (v) { return v.managed; }).length;
    var adopted = s.services.length - managed;
    var total = s.services.length + apps.length;
    var running = svcRunning + apps.filter(appIsRunning).length;
    var guardOn = 0, domainCount = 0;
    var mode = s.guard.mode || 'off';
    Object.keys(s.guard.enabled || {}).forEach(function (k) {
      if (s.guard.enabled[k]) {
        guardOn++;
        domainCount += ((s.guard.groups[k] || {}).domains || []).length;
      }
    });
    if (mode === 'off') { guardOn = 0; domainCount = 0; }
    $('st-total').textContent = total;
    $('st-total-d').textContent = '应用 ' + apps.length + ' · 服务 ' + managed + ' · 系统 ' + adopted;
    $('st-running').textContent = running;
    $('st-running-d').textContent = !total ? '暂无托管项目' : (running === total ? '全部运行中' : (total - running) + ' 个未运行');
    if ($('st-domain')) {
      $('st-domain').textContent = mode === 'off' ? '0（当前未启用拦截）'
        : (domainCount + ' 个（' + GUARD_MODE_LABELS[mode] + ' · ' + (guardOn ? guardOn + ' 组拦截' : '未选分组') + '）');
    }
  }

  function renderServices() {
    var s = S.state, el = $('svc-list');
    if ($('svc-count')) $('svc-count').textContent = s.services.length;
    if (!s.services.length) {
      el.innerHTML = emptyIll('collect', '还没有服务。可添加托管服务或登记已有服务。');
      return;
    }
    el.innerHTML = s.services.map(function (v) {
      var st = v.status || {}, kind = stKind(st);
      var running = kind === 'running';
      var enabled = st.enabled === 'enabled';
      var ops = [];
      if (running) {
        ops.push('<button class="btn sm" data-svc-op="restart" data-key="' + esc(v.name) + '">重启</button>');
        ops.push('<button class="btn sm" data-svc-op="stop" data-key="' + esc(v.name) + '">停止</button>');
      } else {
        ops.push('<button class="btn sm primary" data-svc-op="start" data-key="' + esc(v.name) + '">启动</button>');
      }
      if (enabled) ops.push('<button class="btn sm ghost" data-svc-op="disable" data-key="' + esc(v.name) + '">取消自启</button>');
      else ops.push('<button class="btn sm ghost" data-svc-op="enable" data-key="' + esc(v.name) + '">启用自启</button>');
      ops.push('<button class="btn sm ghost" data-svc-logs="' + esc(v.name) + '" data-unit="' + esc(v.unit) + '">日志</button>');
      if (v.managed) ops.push('<button class="btn sm danger" data-svc-del="' + esc(v.name) + '">删除</button>');
      else ops.push('<button class="btn sm danger" data-svc-unadopt="' + esc(v.unit) + '">取消登记</button>');

      var dotCls = kind === 'running' ? 'on' : kind === 'failed' ? 'failed' : kind === 'pending' ? 'pending' : 'off';
      var stTag = kind === 'running' ? '<span class="tag success">运行中</span>'
        : kind === 'failed' ? '<span class="tag danger">failed</span>'
        : kind === 'pending' ? '<span class="tag warning">' + esc(stLabel(st)) + '</span>'
        : kind === 'missing' ? '<span class="tag danger">单元缺失</span>'
        : '<span class="tag">' + esc(stLabel(st)) + '</span>';
      var extra = [];
      if (v.user) extra.push('<span>用户 <b>' + esc(v.user) + '</b></span>');
      if (v.workdir) extra.push('<span>目录 <b>' + esc(v.workdir) + '</b></span>');
      var more = (extra.length || v.exec)
        ? '<details class="more"><summary>更多</summary>' +
            (extra.length ? '<div class="meta">' + extra.join('') + '</div>' : '') +
            (v.exec ? '<div class="exec">$ ' + esc(v.exec) + '</div>' : '') +
          '</details>'
        : '';
      return '' +
        '<div class="svc">' +
          '<span class="sdot ' + dotCls + '" title="' + esc(stLabel(st)) + '"></span>' +
          '<div class="main">' +
            '<div class="head">' +
              '<span class="title">' + esc(v.title) + '</span>' +
              '<span class="chip">' + esc(v.unit) + '</span>' +
              stTag +
              (v.managed ? '<span class="tag primary">oxctl 托管</span>' : '<span class="tag">系统单元</span>') +
            '</div>' +
            (v.desc ? '<div class="desc">' + esc(v.desc) + '</div>' : '') +
            '<div class="meta">' +
              '<span>自启 <b>' + (enabled ? '已启用' : '未启用') + '</b></span>' +
              (st.pid ? '<span>PID <b>' + esc(st.pid) + '</b></span>' : '') +
              (st.restarts ? '<span>重启 <b>' + esc(st.restarts) + '</b> 次</span>' : '') +
            '</div>' +
            more +
          '</div>' +
          '<div class="ops">' + ops.join('') + '</div>' +
        '</div>';
    }).join('');
  }


  // ---------- 应用卡片（应用模板 / 应用管理共用组件） ----------
  var APP_METHOD_LABELS = { docker: 'Compose', binary: 'Binary', deb: 'deb', rpm: 'rpm' };
  function methodLabel(k) {
    if (!k) return '';
    return APP_METHOD_LABELS[k] || String(k);
  }
  function appIconUrl(kind, key, ver) {
    var u = base + 'api/icon/' + kind + '/' + encodeURIComponent(key);
    if (ver) u += '?v=' + encodeURIComponent(ver);
    return u;
  }
  function acMenu(items) {
    if (!items || !items.length) return '';
    return '<div class="ac-menu">' +
      '<button class="btn sm icon ac-menu-btn" type="button" data-menu-toggle aria-haspopup="menu" aria-expanded="false" aria-label="更多操作">' +
      '<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 9l6 6 6-6"/></svg>' +
      '</button>' +
      '<div class="ac-menu-pop" role="menu">' + items.join('') + '</div>' +
      '</div>';
  }
  function acItem(label, attrs, danger) {
    return '<button type="button" class="mi' + (danger ? ' danger' : '') + '" role="menuitem" ' + attrs + '>' + esc(label) + '</button>';
  }
  function acLink(label, href) {
    return '<a class="mi" role="menuitem" href="' + esc(href) + '" target="_blank" rel="noopener">' + esc(label) + '</a>';
  }
  // 卡片结构（应用模板 / 应用管理共用）：
  // 第一行 名称 + 版本 + 安装方式 + 状态标签；第二行描述；第三行详情折叠；右侧主操作 + 下拉菜单。
  // icon 作为倾斜低透明度水印放在内容层下方（内容层 z-10，水印层 z-0，容器 relative overflow-hidden）。
  function acard(o) {
    var icon = o.icon || '';
    var html = '<article class="acard' + (icon ? '' : ' noicon') + '">';
    if (icon) html += '<div class="ac-wm" aria-hidden="true"><span class="ac-wm-i" style="--wm:url(\'' + esc(icon) + '\')"></span></div>';
    html += '<div class="ac-in"><div class="ac-main">';
    html += '<div class="ac-head">';
    if (icon) {
      html += '<span class="ac-logo"><img src="' + esc(icon) + '" alt="" loading="lazy" onerror="this.closest(\'.acard\').classList.add(\'noicon\');this.parentNode.style.display=\'none\'"></span>';
    }
    html += '<span class="ac-name">' + esc(o.title) + '</span>';
    if (o.version) html += '<span class="ac-ver">v' + esc(o.version) + '</span>';
    if (o.method) html += '<span class="ac-method">' + esc(o.method) + '</span>';
    if (o.tags) html += o.tags;
    html += '</div>';
    if (o.desc) html += '<div class="ac-desc">' + esc(o.desc) + '</div>';
    if (o.details && o.details.length) {
      html += '<details class="more ac-more"><summary>详情</summary><div class="meta">' + o.details.join('') + '</div></details>';
    }
    html += '</div><div class="ac-ops">' + (o.actions || '') + '</div></div></article>';
    return html;
  }

  function renderApps() {
    var s = S.state, el = $('app-list');
    var apps = s.apps || [];
    if ($('app-count')) $('app-count').textContent = apps.length;
    if (!apps.length) {
      el.innerHTML = emptyIll('collect', '还没有注入应用。点击上方「注入应用」添加。');
      return;
    }
    el.innerHTML = apps.map(function (a) {
      var st = a.status || {}, kind = stKind(st), running = kind === 'running';
      var life = !!(a.unit || a.docker);
      var unitEnabled = st.enabled === 'enabled';
      var method = a.template_kind ? methodLabel(a.template_kind)
        : (a.docker ? 'Compose' : (a.unit ? 'systemd' : (a.static ? 'Static' : 'Proxy')));
      var icon = a.has_icon ? appIconUrl('app', a.name, (a.version || '') + '-' + (a.updated_at || '')) : '';
      var tags = '';
      if (!life) tags += '<span class="tag success">已发布</span>';
      else if (kind === 'running') tags += '<span class="tag success">运行中</span>';
      else if (kind === 'failed') tags += '<span class="tag danger">failed</span>';
      else if (kind === 'missing') tags += '<span class="tag danger">目录缺失</span>';
      else tags += '<span class="tag">' + (a.docker ? '已停止' : esc(stLabel(st))) + '</span>';

      var openHref = '/oxapp/' + encodeURIComponent(a.name) + '/';
      var actions = '', menu = [];
      if (life) {
        actions += running
          ? '<button class="btn sm primary" data-app-op="stop" data-key="' + esc(a.name) + '">停止</button>'
          : '<button class="btn sm primary" data-app-op="start" data-key="' + esc(a.name) + '">启动</button>';
        menu.push(acLink('打开', openHref));
        if (running) menu.push(acItem('重启', 'data-app-op="restart" data-key="' + esc(a.name) + '"'));
        if (a.unit) {
          if (unitEnabled) menu.push(acItem('取消自启', 'data-app-op="disable" data-key="' + esc(a.name) + '"'));
          else menu.push(acItem('启用自启', 'data-app-op="enable" data-key="' + esc(a.name) + '"'));
          menu.push(acItem('日志', 'data-app-logs="' + esc(a.name) + '" data-unit="' + esc(a.unit) + '"'));
        }
        menu.push(acItem('移除', 'data-app-del="' + esc(a.name) + '"', true));
        actions += acMenu(menu);
      } else {
        actions += '<a class="btn sm primary" href="' + openHref + '" target="_blank" rel="noopener">打开</a>';
        menu.push(acItem('移除', 'data-app-del="' + esc(a.name) + '"', true));
        actions += acMenu(menu);
      }

      var more = [];
      more.push('<span>路由 <b class="mono">' + esc(a.route) + '</b></span>');
      if (a.static) more.push('<span>静态目录 <b class="mono">' + esc(a.static) + '</b></span>');
      if (a.target) more.push('<span>上游 <b class="mono">' + esc(a.target) + '</b></span>');
      if (a.unit) more.push('<span>单元 <b>' + esc(a.unit) + '</b></span>');
      if (a.unit) more.push('<span>自启 <b>' + (unitEnabled ? '已启用' : '未启用') + '</b></span>');
      if (a.template) more.push('<span>模板 <b>' + esc(a.template) + '</b></span>');
      if (st.pid) more.push('<span>PID <b>' + esc(st.pid) + '</b></span>');
      if (a.docker) more.push('<span>Compose 文件 <b class="mono">' + esc((a.docker.folder || '') + '/' + (a.docker.config_file || 'docker-compose.yml')) + '</b></span>');
      if (a.exec) more.push('<div class="exec">$ ' + esc(a.exec) + '</div>');

      return acard({
        icon: icon, title: a.title, version: a.version || '', method: method,
        tags: tags, desc: a.desc || '', details: more, actions: actions
      });
    }).join('');
  }

  function renderHistory() {
    var s = S.state, el = $('hist');
    if (!s.history.length) { el.innerHTML = '<div class="muted" style="font-size:14px">暂无操作记录</div>'; return; }
    el.innerHTML = s.history.map(function (h) {
      return '<div class="row"><span class="t">' + esc(h.ts) + '</span><span class="who">' + esc(h.actor || 'ui') +
        '</span><span class="a">' + esc(h.action) + '</span><span class="d">' + esc(h.detail) + '</span></div>';
    }).join('');
  }

  function renderGuard() {
    var g = S.state.guard, el = $('guard-cards');
    var mode = g.mode || 'off';
    var fw = g.firewall || {};
    var sel = $('guard-mode');
    if (sel && sel.value !== mode) sel.value = mode;
    var mt = $('guard-mode-tag');
    if (mt) mt.textContent = GUARD_MODE_LABELS[mode] || mode;
    var notes = {
      off: '分组开关仅记录，切换模式后生效。',
      hosts: '已开启分组写入 hosts。',
      firewall: '已开启分组写入 hosts 并下发 IP 规则。'
    };
    if ($('guard-mode-note')) {
      $('guard-mode-note').textContent = (notes[mode] || '') + (fw.error ? ' 下发失败：' + fw.error : '');
    }
    var order = Object.keys(g.groups || {});
    var activeCount = 0;
    el.innerHTML = order.map(function (k) {
      var meta = g.groups[k], on = !!g.enabled[k];
      if (on) activeCount++;
      var tag = on
        ? (mode === 'off' ? '<span class="tag">已选（未启用）</span>' : '<span class="tag success">已拦截</span>')
        : '<span class="tag">放行</span>';
      return '' +
        '<div class="guard-item">' +
          '<div class="ginfo">' +
            '<div class="gt">' + esc(meta.label) + tag + '</div>' +
            (meta.scope ? '<div class="gscope"><span class="gsk">作用域</span>' + esc(meta.scope) + '</div>' : '') +
            (meta.impact ? '<div class="gimpact">影响：' + esc(meta.impact) + '</div>' : '') +
            '<details class="more"><summary>涉及域名</summary>' +
              (meta.desc ? '<div class="gd">' + esc(meta.desc) + '</div>' : '') +
              '<div class="gdetails">' + (meta.domains || []).map(function (d) {
                var note = (meta.details || {})[d] || '';
                return '<div class="gdetail"><span class="chip">' + esc(d) + '</span>' +
                  (note ? '<span class="gdn">' + esc(note) + '</span>' : '') + '</div>';
              }).join('') + '</div>' +
            '</details>' +
          '</div>' +
          '<label class="switch" title="切换">' +
            '<input type="checkbox" data-guard="' + esc(k) + '"' + (on ? ' checked' : '') + '>' +
            '<span class="tr"></span>' +
          '</label>' +
        '</div>';
    }).join('');
    if ($('guard-active-tag')) $('guard-active-tag').textContent = activeCount + '/' + order.length + ' 已开启';
    if ($('bak-path')) $('bak-path').textContent = g.hosts_backup || '—';
    if ($('st-mode')) $('st-mode').textContent = GUARD_MODE_LABELS[mode] || mode;
    if ($('st-hosts')) $('st-hosts').innerHTML = g.hosts_block && g.hosts_block.length ? g.hosts_block.map(esc).join('<br>') : '<span class="muted">无</span>';
    var fwEl = $('st-fw');
    if (fwEl) {
      if (mode !== 'firewall') fwEl.textContent = '未启用';
      else if (fw.applied) fwEl.textContent = '已下发';
      else fwEl.textContent = '未下发（' + (fw.error || '无可下发规则') + '）';
    }
    var tm = [];
    Object.keys(g.timers || {}).forEach(function (t) {
      var v = g.timers[t];
      tm.push('<div>' + esc(t) + '：' + esc(v.enabled) + ' / ' + esc(v.active) + '</div>');
    });
    if ($('st-timers')) $('st-timers').innerHTML = tm.join('');
    $('st-applied').textContent = g.applied_at || '—';
    var c = g.external_conns || [];
    $('st-conntrack').textContent = c.length
      ? c.map(function (x) { return x.dst + ':' + x.port + '  × ' + x.conns; }).join('\n')
      : '（当前没有非内网连接）';
  }

  function renderTemplates() {
    var el = $('tpl-list');
    if (!el) return;
    var list = (S.state && S.state.templates) || [];
    var apps = (S.state && S.state.apps) || [];
    if (!list.length) {
      el.innerHTML = emptyIll('nodata', '没有可用模板。');
      $('tpl-checked-at').textContent = '尚未检查';
      return;
    }
    var checkedAt = '';
    el.innerHTML = list.map(function (t) {
      if (t.checked_at && (!checkedAt || t.checked_at > checkedAt)) checkedAt = t.checked_at;
      var app = null;
      for (var i = 0; i < apps.length; i++) if (apps[i].name === t.app_name) { app = apps[i]; break; }
      var running = app ? appIsRunning(app) : false;

      var tags = '';
      if (t.installed) {
        if (app) tags += running ? '<span class="tag success">运行中</span>' : '<span class="tag">已停止</span>';
        else tags += '<span class="tag success">已部署</span>';
        if (t.update_available) tags += '<span class="tag warning">可更新 v' + esc(t.best_version) + '</span>';
      } else {
        tags += '<span class="tag">未部署</span>';
      }
      if (t.latest && t.latest !== t.version) tags += '<span class="tag">上游 v' + esc(t.latest) + '</span>';
      else if (t.latest_error) tags += '<span class="tag warning" title="' + esc(t.latest_error) + '">检查失败</span>';

      var actions = '', menu = [];
      if (!t.installed) {
        actions = '<button class="btn sm primary" data-tpl-install="' + esc(t.id) + '">部署</button>';
      } else {
        if (app && (app.unit || app.docker)) {
          actions += running
            ? '<button class="btn sm primary" data-app-op="stop" data-key="' + esc(app.name) + '">停止</button>'
            : '<button class="btn sm primary" data-app-op="start" data-key="' + esc(app.name) + '">启动</button>';
        } else if (t.open_url) {
          actions += '<a class="btn sm primary" href="' + esc(t.open_url) + '" target="_blank" rel="noopener">打开</a>';
        }
        if (t.open_url && app && (app.unit || app.docker)) menu.push(acLink('打开', t.open_url));
        if (t.update_available) menu.push(acItem('更新到 v' + t.best_version, 'data-tpl-update="' + esc(t.id) + '"'));
        else menu.push(acItem('重新部署', 'data-tpl-update="' + esc(t.id) + '"'));
        menu.push(acItem('移除', 'data-tpl-rm="' + esc(t.id) + '"', true));
        actions += acMenu(menu);
      }

      var more = [];
      if (t.category) more.push('<span>分类 <b>' + esc(t.category) + '</b></span>');
      if (t.port) more.push('<span>端口 <b>' + esc(t.port) + '</b></span>');
      more.push('<span>方式 <b>' + esc(methodLabel(t.kind) || '—') + '</b></span>');
      if (t.installed && t.app_name) more.push('<span>应用 <b>' + esc(t.app_name) + '</b></span>');
      if (t.installed && t.inputs_value) {
        Object.keys(t.inputs_value).forEach(function (k) {
          more.push('<span>' + esc(k) + ' <b>' + esc(t.inputs_value[k]) + '</b></span>');
        });
      }
      if (t.installed && t.kind === 'docker' && t.compose_project) {
        more.push('<span>Compose 项目 <b>' + esc(t.compose_project) + '</b>' + (t.dockermgr_registered ? '（已登记 fnOS Docker）' : '（未登记 fnOS Docker）') + '</span>');
      }
      if (t.checked_at) more.push('<span>检查于 <b>' + esc(t.checked_at) + '</b></span>');
      if (t.latest_error) more.push('<span title="' + esc(t.latest_error) + '">上游检查失败</span>');
      if (t.homepage) more.push('<a href="' + esc(t.homepage) + '" target="_blank" rel="noopener">项目主页</a>');

      var ver = t.installed && t.installed_version ? t.installed_version : t.version;
      var icon = t.has_icon ? appIconUrl('tpl', t.id, ver) : '';
      return acard({
        icon: icon, title: t.title, version: ver, method: methodLabel(t.kind),
        tags: tags, desc: t.desc || '', details: more, actions: actions
      });
    }).join('');
    $('tpl-checked-at').textContent = checkedAt ? ('检查于 ' + checkedAt) : '尚未检查';
  }

  function setBtnHtml(btn, html) {
    if (!btn) return;
    if (btn._oxHtml !== html) { btn._oxHtml = html; btn.innerHTML = html; }
  }
  function fmtBytes(n) {
    n = Number(n) || 0;
    if (n >= 1048576) return (n / 1048576).toFixed(n >= 10485760 ? 0 : 1) + ' MB';
    if (n >= 1024) return Math.round(n / 1024) + ' KB';
    return n + ' B';
  }

  function abHostedHtml(hosted) {
    if (!hosted || !hosted.length) {
      return '<div class="uh-title">托管与注入的服务</div>' +
        '<div class="uh-empty">当前没有。</div>';
    }
    var running = hosted.filter(function (h) { return h.running; }).length;
    return '<div class="uh-title">托管与注入的服务（' + hosted.length + ' 个，运行中 ' + running + ' 个）</div>' +
      hosted.map(function (h) {
        var where = h.docker ? ('docker compose · ' + h.project) : h.unit;
        return '<div class="uh-item">' +
          '<span class="dot ' + (h.running ? 'green' : '') + '"></span>' +
          '<span class="uh-t">' + esc(h.title) + '</span>' +
          '<span class="chip">' + esc(where) + '</span>' +
          (h.running ? '<span class="tag success">运行中</span>' : '<span class="tag">已停止</span>') +
          '</div>';
      }).join('');
  }

  function renderAbout() {
    var s = S.state;
    if (!s) return;
    var u = s.update || {}, job = u.job || {}, a = s.app || {};
    $('ab-ver').textContent = 'v' + (u.current_version || a.version || '—');
    if ($('ab-data')) $('ab-data').textContent = a.data_dir || '—';
    $('ab-checked-at').textContent = u.checked_at ? ('检查于 ' + u.checked_at) : '尚未检查更新';
    var st = [];
    if (!u.checked_at) {
      st.push('<div class="upd-line"><span class="tag">尚未检查更新</span></div>');
    } else if (u.update_available) {
      st.push('<div class="upd-line"><span class="tag warning">发现更新</span>' +
        '<span class="tag primary">GitHub v' + esc(u.latest_version || '?') + '</span>' +
        (u.latest_commit ? '<span class="chip">' + esc(u.latest_commit.slice(0, 7)) + '</span>' : '') +
        (u.update_reason ? '<span class="muted" style="font-size:13px">' + esc(u.update_reason) + '</span>' : '') + '</div>');
    } else {
      st.push('<div class="upd-line"><span class="tag success">已是最新</span>' +
        (u.latest_version ? '<span class="tag">GitHub v' + esc(u.latest_version) + '</span>' : '') +
        (u.latest_commit ? '<span class="chip">' + esc(u.latest_commit.slice(0, 7)) + '</span>' : '') + '</div>');
    }
    if (u.latest_commit_title) {
      st.push('<div class="upd-sub">最新提交：' + esc(u.latest_commit_title) + (u.latest_commit_time ? ' · ' + esc(u.latest_commit_time) : '') + '</div>');
    }
    if (u.mirror) st.push('<div class="upd-sub">加速前缀：<code>' + esc(u.mirror) + '</code></div>');
    if (job.state === 'running' || S.upgrading) {
      st.push('<div class="upd-box warn"><span class="spin"></span>正在更新 v' + esc(job.from_version || u.current_version || '?') +
        ' → v' + esc(job.to_version || u.latest_version || '?') + '，面板会短暂不可用…</div>');
    } else if (job.state === 'done') {
      var stopped = job.stopped_after || [];
      var wasRunning = (job.hosted_before || []).filter(function (h) { return h.running; }).length;
      if (stopped.length) {
        st.push('<div class="upd-box warn">更新完成：v' + esc(job.from_version || '?') + ' → v' + esc(job.to_version || '?') + '；未运行：' +
          stopped.map(function (x) { return '<b>' + esc(x.title || x.name) + '</b>' + (x.unit ? '（' + esc(x.unit) + '）' : (x.project ? '（' + esc(x.project) + '）' : '')); }).join('、') +
          '</div>');
      } else {
        st.push('<div class="upd-box ok">更新完成：v' + esc(job.from_version || '?') + ' → v' + esc(job.to_version || '?') +
          (wasRunning ? '；托管服务均正常运行。' : '。') + '</div>');
      }
    } else if (job.state === 'failed') {
      st.push('<div class="upd-box err">更新失败：' + esc(job.error || ('退出码 ' + (job.rc == null ? '?' : job.rc))) + '（' + esc(job.finished_at || '') + '）</div>');
    }
    $('ab-upd-status').innerHTML = st.join('');
    $('ab-hosted').innerHTML = abHostedHtml(u.hosted);
    var logEl = $('ab-log');
    if (job.log_tail) { logEl.style.display = ''; logEl.textContent = job.log_tail; }
    else { logEl.style.display = 'none'; logEl.textContent = ''; }
    var runBtn = $('btn-upd-run');
    if (runBtn) {
      runBtn.disabled = !!S.upgrading || !!S.upgradeDownloading || job.state === 'running';
      if (S.upgradeDownloading) { /* 下载进度由进度轮询负责更新按钮文案 */ }
      else if (S.upgrading || job.state === 'running') setBtnHtml(runBtn, '<span class="spin"></span> 正在更新并重启 oxctl…');
      else setBtnHtml(runBtn, '从 GitHub 覆盖更新');
    }
  }

  function renderAll() {
    if (!S.state) return;
    renderDashboard(); renderHeader(); renderTemplates(); renderServices(); renderApps(); renderHistory(); renderGuard(); renderAbout();
  }

  async function load(quiet) {
    try {
      var d = await api('api/state');
      S.state = d;
      if (d.app.api_token) { S.token = d.app.api_token; localStorage.setItem('oxctl_token', S.token); }
      $('tok').classList.remove('show');
      if ($('load-failed')) $('load-failed').style.display = 'none';
      renderAll();
      var uj = (d.update || {}).job || {};
      if (uj.state === 'running' && !S.upgrading) startUpgradePoll();
    } catch (e) {
      if (!S.state && $('load-failed')) {
        $('load-failed-msg').textContent = (e && e.message) || '无法连接 oxctl 服务';
        $('load-failed').style.display = 'flex';
      }
      if (!quiet) showErr(e);
    }
  }

  // ---------- 从 GitHub 覆盖更新 oxctl ----------
  function startUpgradePoll() {
    if (S.upgrading) return;
    S.upgrading = true;
    renderAbout();
    (async function () {
      for (var i = 0; i < 120; i++) {
        await new Promise(function (res) { setTimeout(res, 1000); });
        try {
          var d = await api('api/state');
          S.state = d;
          renderAll();
          var job = (d.update || {}).job || {};
          if (job.state && job.state !== 'running' && job.state !== 'idle') {
            S.upgrading = false;
            if (job.state === 'done') {
              var stopped = job.stopped_after || [];
              if (stopped.length) {
                toast('更新完成，但有 ' + stopped.length + ' 个托管服务未运行：' + stopped.map(function (x) { return x.title || x.name; }).join('、'), 'warn', 8000);
              } else {
                toast('更新完成：v' + (job.to_version || '?') + '，oxctl 已重启', 'ok', 6000);
              }
            } else {
              toast('更新失败：' + (job.error || '详见「关于」页日志'), 'err', 8000);
            }
            await load(true);
            return;
          }
        } catch (e) { /* 重启期间服务不可用，继续等待 */ }
      }
      S.upgrading = false;
      toast('等待更新结果超时，请稍后刷新页面查看', 'warn', 6000);
      await load(true);
    })();
  }

  // ---------- 操作 ----------
  async function svcOp(name, op, btn) {
    if (btn) { btn.disabled = true; btn.innerHTML = '<span class="spin"></span>'; }
    try {
      await api('api/services/' + encodeURIComponent(name) + '/action', { method: 'POST', body: { action: op } });
      toast('已执行：' + name + ' ' + op, 'ok');
    } catch (e) { showErr(e); }
    await load(true);
  }
  async function doCreate() {
    var body = {
      name: $('f-name').value.trim(),
      title: $('f-title').value.trim(),
      exec: $('f-exec').value.trim(),
      workdir: $('f-workdir').value.trim() || '/',
      user: $('f-user').value.trim() || 'root',
      restart: $('f-restart').value,
      desc: $('f-desc').value.trim()
    };
    if (!body.name || !body.exec) { showErr('请填写标识与执行命令'); return; }
    var b = $('btn-create'); b.disabled = true; b.innerHTML = '<span class="spin"></span> 创建中…';
    try {
      var r = await api('api/services', { method: 'POST', body: body });
      if (r.warning) toast(r.warning, 'err'); else toast('服务已创建并启动：' + r.service.unit, 'ok');
      $('f-name').value = ''; $('f-title').value = ''; $('f-exec').value = ''; $('f-desc').value = '';
      $('add-card').style.display = 'none';
    } catch (e) { showErr(e); }
    b.disabled = false; b.textContent = '创建并启动';
    await load(true);
  }
  async function doAdopt() {
    var unit = $('f-unit').value.trim();
    if (!unit) { showErr('请填写 unit 名称'); return; }
    try {
      await api('api/adopt', { method: 'POST', body: { unit: unit, title: $('f-adopt-title').value.trim() } });
      toast('已登记：' + unit, 'ok');
      $('f-unit').value = ''; $('f-adopt-title').value = '';
      $('adopt-card').style.display = 'none';
    } catch (e) { showErr(e); }
    await load(true);
  }
  async function openLogs(name, unit) {
    S.logsUnit = name;
    $('log-title').textContent = unit || name;
    $('log-unit').textContent = '';
    $('log-body').textContent = '加载中…';
    $('log-modal').classList.add('show');
    await reloadLogs();
  }
  async function reloadLogs() {
    if (!S.logsUnit) return;
    try {
      var d = await api('api/services/' + encodeURIComponent(S.logsUnit) + '/logs?lines=150');
      $('log-body').textContent = d.log || '(暂无日志)';
    } catch (e) { $('log-body').textContent = '加载失败：' + e.message; }
  }
  async function toggleGuard(k, on, el) {
    if (el) el.disabled = true;
    try {
      var body = {}; body[k] = on;
      await api('api/guard', { method: 'POST', body: body });
      var off = (S.state.guard.mode || 'off') === 'off';
      toast((on ? '已选中：' : '已放行：') + S.state.guard.groups[k].label + (off ? '（切换模式后生效）' : ''), 'ok');
    } catch (e) { showErr(e); }
    await load(true);
  }
  async function doCreateApp() {
    var body = {
      name: $('a-name').value.trim(),
      title: $('a-title').value.trim(),
      target: $('a-target').value.trim(),
      static: $('a-static').value.trim(),
      icon: $('a-icon').value.trim(),
      unit: $('a-unit').value.trim(),
      exec: $('a-exec').value.trim(),
      desc: $('a-desc').value.trim()
    };
    if (!body.name) { showErr('请填写标识 name'); return; }
    if (!body.target && !body.static) { showErr('请填写目标地址或静态目录'); return; }
    var b = $('btn-app-create'); b.disabled = true; b.innerHTML = '<span class="spin"></span> 注入中…';
    try {
      var r = await api('api/apps', { method: 'POST', body: body });
      if (r.warning) toast(r.warning, 'err'); else toast('已注入并发布到桌面：' + body.name + ' → ' + r.app.route, 'ok');
      ['a-name', 'a-title', 'a-target', 'a-static', 'a-icon', 'a-unit', 'a-exec', 'a-desc'].forEach(function (id) { $(id).value = ''; });
      $('app-add-card').style.display = 'none';
    } catch (e) { showErr(e); }
    b.disabled = false; b.textContent = '注入并发布到桌面';
    await load(true);
  }
  async function appOp(name, op, btn) {
    if (btn) { btn.disabled = true; btn.innerHTML = '<span class="spin"></span>'; }
    try {
      await api('api/apps/' + encodeURIComponent(name) + '/action', { method: 'POST', body: { action: op } });
      toast('已执行：' + name + ' ' + op, 'ok');
    } catch (e) { showErr(e); }
    await load(true);
  }
  // ---------- 应用模板 ----------
  function findTpl(id) {
    var list = (S.state && S.state.templates) || [];
    for (var i = 0; i < list.length; i++) if (list[i].id === id) return list[i];
    return null;
  }
  function openTplModal(id) {
    var tpl = findTpl(id);
    if (!tpl) return;
    S.tplCurrent = tpl;
    $('tpl-modal-title').textContent = '部署 ' + tpl.title;
    $('tpl-modal-ver').textContent = 'v' + tpl.version;
    $('tpl-modal-desc').textContent = tpl.desc || '';
    var html = '';
    (tpl.inputs || []).forEach(function (inp) {
      html += '<div class="field col-12"><label>' + esc(inp.label) + '</label>' +
        '<input class="mono" data-tpl-input="' + esc(inp.key) + '" value="' + esc(inp.default || '') + '" autocomplete="off" spellcheck="false">' +
        (inp.help ? '<div class="tpl-note">' + esc(inp.help) + '</div>' : '') + '</div>';
    });
    if (!html) html = '<div class="col-12 muted" style="font-size:14px">无需参数，直接部署即可。</div>';
    $('tpl-modal-inputs').innerHTML = html;
    $('tpl-modal-tip').textContent = '';
    $('btn-tpl-deploy').disabled = false;
    $('btn-tpl-deploy').textContent = '部署';
    $('tpl-modal').classList.add('show');
  }
  function closeTplModal() {
    $('tpl-modal').classList.remove('show');
    S.tplCurrent = null;
  }
  // 部署进度：按钮内只更新文字节点，转圈圈（.spin）DOM 常驻，避免每次刷新进度都重建重播动画
  function btnBusy(btn, text) {
    if (!btn._busyText || !btn.contains(btn._busyText)) {
      btn.classList.add('busy');
      btn.innerHTML = '<span class="spin"></span><span class="btn-busy-x"></span>';
      btn._busyText = btn.querySelector('.btn-busy-x');
    }
    var t = String(text == null ? '' : text);
    if (btn._busyText.textContent !== t) btn._busyText.textContent = t;
  }
  function btnBusyReset(btn) {
    if (!btn) return;
    btn.classList.remove('busy');
    btn._busyText = null;
  }
  function tplProgText(pr) {
    switch (pr && pr.phase) {
      case 'download': {
        var pct = pr.total > 0 ? Math.min(100, Math.floor(pr.bytes * 100 / pr.total)) : null;
        var tip = '正在下载 ' + (pr.label || '安装包') + (pr.count > 1 ? '（' + pr.index + '/' + pr.count + '）' : '');
        if (pr.stalled_sec >= 3) tip += ' · 已停滞 ' + Math.floor(pr.stalled_sec) + ' 秒';
        return [pct === null ? '下载中…' : ('下载中 ' + pct + '%'), tip];
      }
      case 'pull':
        return ['拉取镜像… ' + Math.floor(pr.elapsed_sec || 0) + ' 秒', '正在拉取 Docker 镜像（docker compose pull），镜像较大时可能需要几分钟'];
      case 'unpack':
        return ['解压安装…', '正在校验并解压安装包到应用目录'];
      case 'config':
        return ['写入配置…', '正在写入配置并登记到 fnOS 应用中心'];
      case 'icon':
        return ['获取图标…', '正在获取应用图标'];
      case 'provision':
        return ['写入应用资源…', '正在写入应用目录、配置与图标'];
      case 'register':
        return ['注册应用中心…', '正在登记到 fnOS 应用中心'];
      case 'start':
        return ['启动服务…', '正在创建桌面入口并启动服务'];
      case 'done':
        return ['部署完成', ''];
      case 'failed':
        return ['部署失败', pr.error || '部署失败'];
    }
    return null;
  }
  async function doTplDeploy() {
    var tpl = S.tplCurrent;
    if (!tpl) return;
    var inputs = {};
    document.querySelectorAll('#tpl-modal-inputs [data-tpl-input]').forEach(function (el) {
      inputs[el.getAttribute('data-tpl-input')] = el.value.trim();
    });
    var b = $('btn-tpl-deploy');
    var tipEl = $('tpl-modal-tip');
    var t0 = Date.now() / 1000;
    b.disabled = true;
    btnBusy(b, '准备中…');
    tipEl.textContent = '正在连接部署服务…';
    // 部署与下载在 POST 内同步进行；同时轮询进度，把阶段与下载百分比显示在按钮里
    var timer = setInterval(async function () {
      try {
        var pr = (await api('api/templates/install/progress')).progress;
        if (!pr || pr.tid !== tpl.id || (pr.started_at && pr.started_at < t0 - 1)) return;
        var v = tplProgText(pr);
        if (!v) return;
        btnBusy(b, v[0]);
        if (v[1]) tipEl.textContent = v[1];
      } catch (e) { /* 忽略进度查询失败，继续等 POST 返回 */ }
    }, 350);
    try {
      var r = await api('api/templates/' + encodeURIComponent(tpl.id) + '/install', { method: 'POST', body: { inputs: inputs } });
      clearInterval(timer);
      if (r.warning) toast(r.warning, 'err');
      if (r.notice) toast(r.notice, 'warn', 8000);
      if (!r.warning && !r.notice) toast('已部署：' + tpl.title + ' v' + tpl.version, 'ok');
      closeTplModal();
    } catch (e) {
      clearInterval(timer);
      showErr(e);
      tipEl.textContent = String((e && e.message) || e);
    }
    btnBusyReset(b);
    b.disabled = false;
    b.textContent = '部署';
    await load(true);
  }
  async function tplUpdate(id, btn) {
    var tpl = findTpl(id);
    if (!tpl) return;
    var msg = tpl.update_available
      ? ('更新 ' + tpl.title + ' 到 v' + tpl.best_version + ' ？\n将保留数据与当前参数。')
      : ('重新部署 ' + tpl.title + ' v' + tpl.version + ' ？\n将保留数据与当前参数。');
    if (!confirm(msg)) return;
    if (btn) { btn.disabled = true; btn.innerHTML = '<span class="spin"></span> 更新中…'; }
    try {
      var r = await api('api/templates/' + encodeURIComponent(id) + '/update', { method: 'POST', body: {} });
      if (r.warning) toast(r.warning, 'err'); else toast('已更新：' + tpl.title + ' → v' + r.to, 'ok');
    } catch (e) { showErr(e); }
    await load(true);
  }
  async function tplRemove(id) {
    var tpl = findTpl(id);
    if (!tpl) return;
    if (!confirm('卸载 ' + tpl.title + ' ？\n应用入口、服务与数据目录将一并删除（不可恢复）。')) return;
    try {
      await api('api/templates/' + encodeURIComponent(id), { method: 'DELETE' });
      toast('已卸载：' + tpl.title, 'ok');
    } catch (e) { showErr(e); }
    await load(true);
  }
  // ---------- 事件 ----------
  function closeAcMenus(except) {
    document.querySelectorAll('.ac-menu.open').forEach(function (m) {
      if (m === except) return;
      m.classList.remove('open');
      var b = m.querySelector('[data-menu-toggle]');
      if (b) b.setAttribute('aria-expanded', 'false');
      var c = m.closest('.acard');
      if (c) c.classList.remove('menu-open');
    });
  }
  function toggleAcMenu(btn) {
    var wrap = btn.closest('.ac-menu');
    if (!wrap) return;
    var wasOpen = wrap.classList.contains('open');
    closeAcMenus();
    if (wasOpen) return;
    wrap.classList.add('open');
    // 抬升菜单所在卡片的层叠顺序，避免菜单被后面的卡片盖住（.ac-in 的 z-index 会形成层叠上下文）
    var card = wrap.closest('.acard');
    if (card) card.classList.add('menu-open');
    btn.setAttribute('aria-expanded', 'true');
    var pop = wrap.querySelector('.ac-menu-pop');
    if (!pop) return;
    pop.style.visibility = 'hidden';
    pop.style.display = 'block';
    var r = btn.getBoundingClientRect();
    var w = pop.offsetWidth, h = pop.offsetHeight;
    pop.style.left = Math.min(Math.max(8, r.right - w), Math.max(8, window.innerWidth - w - 8)) + 'px';
    var top = r.bottom + 6;
    if (top + h > window.innerHeight - 8) top = Math.max(8, r.top - 6 - h);
    pop.style.top = top + 'px';
    pop.style.display = '';
    pop.style.visibility = '';
  }
  window.addEventListener('resize', function () { closeAcMenus(); });
  window.addEventListener('scroll', function () { closeAcMenus(); }, true);

  document.addEventListener('click', function (ev) {
    var mb = ev.target.closest('[data-menu-toggle]');
    if (mb) { toggleAcMenu(mb); return; }
    if (ev.target.closest('.ac-menu-pop .mi')) closeAcMenus();
    else if (!ev.target.closest('.ac-menu-pop')) closeAcMenus();
    var t = ev.target.closest('[data-tab],[data-svc-op],[data-svc-logs],[data-svc-del],[data-svc-unadopt],[data-app-op],[data-app-logs],[data-app-del],[data-tpl-install],[data-tpl-update],[data-tpl-rm]');
    if (!t) return;
    if (t.dataset.tab) {
      document.querySelectorAll('.nav-item').forEach(function (x) { x.classList.toggle('active', x === t); });
      document.querySelectorAll('section.panel').forEach(function (p) { p.classList.toggle('active', p.id === 'panel-' + t.dataset.tab); });
      var meta = TAB_META[t.dataset.tab] || ['', ''];
      $('tab-title').textContent = meta[0];
      if ($('tab-sub')) $('tab-sub').textContent = meta[1];
      return;
    }
    if (t.dataset.tplInstall) { openTplModal(t.dataset.tplInstall); return; }
    if (t.dataset.tplUpdate) { tplUpdate(t.dataset.tplUpdate, t); return; }
    if (t.dataset.tplRm) { tplRemove(t.dataset.tplRm); return; }
    if (t.dataset.appLogs) { openLogs(t.dataset.appLogs, t.dataset.unit); return; }
    if (t.dataset.appOp) { appOp(t.dataset.key, t.dataset.appOp, t); return; }
    if (t.dataset.appDel) {
      if (!confirm('移除注入应用 ' + t.dataset.appDel + ' ？桌面入口与路由将一并删除。')) return;
      (async function () {
        try { await api('api/apps/' + encodeURIComponent(t.dataset.appDel), { method: 'DELETE' }); toast('已移除：' + t.dataset.appDel, 'ok'); }
        catch (e) { showErr(e); }
        await load(true);
      })();
      return;
    }
    if (t.dataset.svcOp) { svcOp(t.dataset.key, t.dataset.svcOp, t); return; }
    if (t.dataset.svcLogs) { openLogs(t.dataset.svcLogs, t.dataset.unit); return; }
    if (t.dataset.svcDel) {
      if (!confirm('删除服务 ' + t.dataset.svcDel + ' ？将停止并移除服务单元。')) return;
      (async function () {
        try { await api('api/services/' + encodeURIComponent(t.dataset.svcDel), { method: 'DELETE' }); toast('已删除：' + t.dataset.svcDel, 'ok'); }
        catch (e) { showErr(e); }
        await load(true);
      })();
      return;
    }
    if (t.dataset.svcUnadopt) {
      (async function () {
        try { await api('api/adopt/' + encodeURIComponent(t.dataset.svcUnadopt), { method: 'DELETE' }); toast('已取消登记', 'ok'); }
        catch (e) { showErr(e); }
        await load(true);
      })();
    }
  });
  document.addEventListener('change', function (ev) {
    var i = ev.target.closest('[data-guard]');
    if (i) toggleGuard(i.dataset.guard, i.checked, i);
  });

  var FORM_CARDS = ['app-add-card', 'add-card', 'adopt-card'];
  function toggleFormCard(id) {
    var c = $(id), open = c.style.display === 'none';
    FORM_CARDS.forEach(function (x) { if (x !== id) $(x).style.display = 'none'; });
    c.style.display = open ? '' : 'none';
    return open;
  }
  async function loadUnitSuggest() {
    var tip = $('adopt-tip'), dl = $('unit-suggest');
    try {
      var d = await api('api/systemd/units');
      var units = d.units || [];
      dl.innerHTML = units.map(function (u) { return '<option value="' + esc(u) + '"></option>'; }).join('');
      tip.textContent = units.length
        ? '可登记 ' + units.length + ' 个系统服务，输入可筛选。'
        : '没有可登记的服务。';
    } catch (e) {
      tip.textContent = '读取失败，可手动输入 unit 名称。';
    }
  }
  $('btn-show-add').onclick = function () {
    if (toggleFormCard('add-card')) $('f-name').focus();
  };
  $('btn-show-adopt').onclick = function () {
    if (toggleFormCard('adopt-card')) { $('f-unit').focus(); loadUnitSuggest(); }
  };
  $('btn-cancel-add').onclick = function () { $('add-card').style.display = 'none'; };
  $('btn-show-app-add').onclick = function () {
    if (toggleFormCard('app-add-card')) $('a-name').focus();
  };
  $('btn-app-cancel').onclick = function () { $('app-add-card').style.display = 'none'; };
  $('btn-app-create').onclick = doCreateApp;
  $('btn-create').onclick = doCreate;
  $('btn-adopt').onclick = doAdopt;
  $('btn-guard-apply').onclick = async function () {
    try { await api('api/guard/apply', { method: 'POST', body: {} }); toast('已按当前模式重新应用拦截规则', 'ok'); }
    catch (e) { showErr(e); }
    await load(true);
  };
  var pendingGuardMode = null;
  async function setGuardMode(mode) {
    try {
      await api('api/guard', { method: 'POST', body: { mode: mode } });
      toast('已切换拦截模式：' + (GUARD_MODE_LABELS[mode] || mode), 'ok');
    } catch (e) { showErr(e); }
    await load(true);
  }
  function closeModeModal() { $('mode-modal').classList.remove('show'); pendingGuardMode = null; }
  $('guard-mode').addEventListener('change', function () {
    var want = this.value, cur = ((S.state && S.state.guard && S.state.guard.mode) || 'off');
    if (want === cur) return;
    if (!S.modeWarned) {
      pendingGuardMode = want;
      this.value = cur;
      $('mode-modal-sub').textContent = '从「' + (GUARD_MODE_LABELS[cur] || cur) + '」切换到「' + (GUARD_MODE_LABELS[want] || want) + '」。';
      $('mode-modal').classList.add('show');
      return;
    }
    setGuardMode(want);
  });
  $('btn-mode-ok').onclick = function () { var m = pendingGuardMode; closeModeModal(); if (m) { S.modeWarned = true; setGuardMode(m); } };
  $('btn-mode-cancel').onclick = function () { closeModeModal(); $('guard-mode').value = ((S.state && S.state.guard && S.state.guard.mode) || 'off'); };
  $('btn-mode-cancel2').onclick = function () { closeModeModal(); $('guard-mode').value = ((S.state && S.state.guard && S.state.guard.mode) || 'off'); };
  $('mode-modal').addEventListener('click', function (e) { if (e.target === $('mode-modal')) { closeModeModal(); $('guard-mode').value = ((S.state && S.state.guard && S.state.guard.mode) || 'off'); } });
  $('btn-guard-clear').onclick = async function () {
    try {
      var body = { mode: 'off' };
      Object.keys(S.state.guard.groups || {}).forEach(function (k) { body[k] = false; });
      await api('api/guard', { method: 'POST', body: body });
      toast('已关闭全部拦截并还原', 'ok');
    }
    catch (e) { showErr(e); }
    await load(true);
  };
  $('btn-log-close').onclick = function () { $('log-modal').classList.remove('show'); S.logsUnit = null; };
  $('btn-log-reload').onclick = reloadLogs;
  $('log-modal').addEventListener('click', function (e) {
    if (e.target === $('log-modal')) { $('log-modal').classList.remove('show'); S.logsUnit = null; }
  });
  $('btn-tok').onclick = function () {
    S.token = $('tok-input').value.trim();
    localStorage.setItem('oxctl_token', S.token);
    load();
    connectWs(true);
  };
  $('tok-input').addEventListener('keydown', function (e) { if (e.key === 'Enter') $('btn-tok').click(); });
  $('btn-load-retry').onclick = function () { load(); connectWs(true); };
  // 免责声明交互
  $('disc-ok').onclick = closeDisclaimer;
  $('disc-close').onclick = closeDisclaimer;
  $('disc-modal').addEventListener('click', function (e) {
    if (e.target === $('disc-modal') || e.target.classList.contains('dmodal-wrap') || e.target.classList.contains('dmodal-mask')) closeDisclaimer();
  });
  if ($('btn-show-disc')) $('btn-show-disc').onclick = function (e) { if (e) e.preventDefault(); showDisclaimer(); };
  function updMirror() {
    var m = $('upd-mirror');
    return m ? (m.value || '').trim() : '';
  }
  $('btn-upd-check').onclick = async function () {
    var b = this;
    b.disabled = true;
    b.innerHTML = '<span class="spin"></span> 检查中…';
    try {
      var r = await api('api/update/check', { method: 'POST', body: { mirror: updMirror() } });
      if (r.update_available) {
        toast('发现更新：GitHub ' + (r.latest_version ? 'v' + r.latest_version : 'main') + (r.latest_commit ? '（' + r.latest_commit.slice(0, 7) + '）' : '') + '，' + (r.update_reason || ''), 'warn', 5000);
      } else {
        toast('已是最新版本（v' + r.current_version + '）', 'ok', 4000);
      }
    } catch (e) { showErr(e); }
    b.disabled = false;
    b.textContent = '检查更新';
    await load(true);
  };
  $('btn-upd-run').onclick = async function () {
    if (!S.state || S.upgrading || S.upgradeDownloading) return;
    var u = S.state.update || {};
    var job = u.job || {};
    if (job.state === 'running') { toast('已有更新任务正在执行，请稍候', 'warn'); startUpgradePoll(); return; }
    var hosted = u.hosted || [];
    var running = hosted.filter(function (h) { return h.running; });
    var mirror = updMirror();
    var lines = [
      '从 GitHub 更新 oxctl 到最新版本？',
      '',
      '当前 v' + u.current_version + (u.latest_version ? ' → GitHub v' + u.latest_version + (u.latest_commit ? '（' + u.latest_commit.slice(0, 7) + '）' : '') : ''),
      '下载方式：' + (mirror ? ('加速前缀 ' + mirror) : '直连 GitHub'),
      '将覆盖程序文件，保留数据与已部署应用；面板会短暂不可用。'
    ];
    if (hosted.length) {
      lines.push('');
      lines.push('托管/注入服务 ' + hosted.length + ' 个（运行中 ' + running.length + ' 个）不会被停止，更新后自动核对。');
    }
    if (!confirm(lines.join('\n'))) return;
    var b = this;
    var spin = '<span class="spin"></span> ';
    S.upgradeDownloading = true;
    b.disabled = true;
    setBtnHtml(b, spin + '准备下载…');
    // 下载在 POST /api/upgrade 内同步进行；同时轮询进度，把字节数/停滞秒数显示在按钮里
    var timer = setInterval(async function () {
      try {
        var pr = (await api('api/upgrade/progress')).progress;
        if (!pr || !pr.active) return;
        if (pr.phase === 'download') {
          var txt = '下载中 ';
          if (pr.total > 0) txt += Math.min(100, Math.floor(pr.bytes * 100 / pr.total)) + '% · ';
          txt += fmtBytes(pr.bytes);
          if (pr.total > 0) txt += ' / ' + fmtBytes(pr.total);
          if (pr.stalled_sec >= 3) txt += ' · 停滞 ' + Math.floor(pr.stalled_sec) + ' 秒';
          setBtnHtml(b, spin + esc(txt));
        } else if (pr.phase === 'prepare') {
          setBtnHtml(b, spin + '解压校验中…');
        } else if (pr.phase === 'starting') {
          setBtnHtml(b, spin + '启动安装…');
        }
      } catch (e) { /* 忽略进度查询失败，继续等 POST 返回 */ }
    }, 400);
    try {
      var r = await api('api/upgrade', { method: 'POST', body: { mirror: mirror } });
      clearInterval(timer);
      S.upgradeDownloading = false;
      if (r.update) S.state.update = r.update;
      toast('已开始更新：v' + r.from_version + ' → v' + r.to_version + '，oxctl 即将重启…', 'warn', 6000);
      startUpgradePoll();
    } catch (e) {
      clearInterval(timer);
      S.upgradeDownloading = false;
      showErr(e);
      await load(true);
    }
  };
  $('btn-tpl-check').onclick = async function () {
    var b = this;
    b.disabled = true;
    b.innerHTML = '<span class="spin"></span> 检查中…';
    try {
      var r = await api('api/templates/check', { method: 'POST', body: {} });
      toast('已检查 ' + ((r.templates || []).length) + ' 个模板的上游版本', 'ok');
    } catch (e) { showErr(e); }
    b.disabled = false;
    b.textContent = '检查上游版本';
    await load(true);
  };
  $('btn-tpl-deploy').onclick = doTplDeploy;
  $('btn-tpl-cancel').onclick = closeTplModal;
  $('tpl-modal').addEventListener('click', function (e) { if (e.target === $('tpl-modal')) closeTplModal(); });
  document.addEventListener('keydown', function (e) {
    if (e.key !== 'Escape') return;
    if (document.querySelector('.ac-menu.open')) { closeAcMenus(); return; }
    if ($('tpl-modal').classList.contains('show')) { closeTplModal(); return; }
    closeDisclaimer();
  });
  // ---------- 实时通道：与 fnOS 官方 /websocket?type=main 同协议 ----------
  function connectWs(force) {
    if (S.ws && !force && (S.ws.readyState === 0 || S.ws.readyState === 1)) return;
    if (S.ws) { try { S.ws.onclose = null; S.ws.close(); } catch (e) {} }
    if (force) S.wsRetry = 0;
    setWsStatus('connecting');
    var proto = location.protocol === 'https:' ? 'wss://' : 'ws://';
    var url = proto + location.host + base + 'websocket?type=main';
    if (S.token) url += '&token=' + encodeURIComponent(S.token);
    var ws;
    try { ws = new WebSocket(url); }
    catch (e) { scheduleReconnect(); return; }
    S.ws = ws;
    ws.onopen = function () {
      S.wsRetry = 0;
      setWsStatus('open');
      load(true);
    };
    ws.onmessage = function (ev) {
      var d;
      try { d = JSON.parse(ev.data); } catch (e) { return; }
      if (d.res === 'pong') return;
      var hit = (d.notify && d.notify.indexOf('oxctl.state') >= 0) || d.sysNotify;
      if (!hit) return;
      if (S.reloadTimer) clearTimeout(S.reloadTimer);
      S.reloadTimer = setTimeout(function () { S.reloadTimer = null; load(true); }, 120);
    };
    ws.onclose = function () {
      if (S.ws !== ws) return;
      S.ws = null;
      setWsStatus('closed');
      scheduleReconnect();
    };
    ws.onerror = function () { /* onclose 负责重连 */ };
  }
  function scheduleReconnect() {
    if (S.reconnectTimer) clearTimeout(S.reconnectTimer);
    var delay = Math.min(5000, 1000 * Math.pow(2, S.wsRetry++));
    S.reconnectTimer = setTimeout(function () { S.reconnectTimer = null; connectWs(); }, delay);
  }
  setInterval(function () {
    if (S.ws && S.ws.readyState === 1) {
      try { S.ws.send(JSON.stringify({ req: 'ping' })); } catch (e) {}
    }
  }, 15000);

  // init
  (function () {
    var m = $('upd-mirror');
    if (!m) return;
    try { m.value = localStorage.getItem('oxctl_gh_mirror') || ''; } catch (e) { /* ignore */ }
    m.addEventListener('input', function () {
      try { localStorage.setItem('oxctl_gh_mirror', m.value.trim()); } catch (e) { /* ignore */ }
    });
  })();
  load().then(function () { connectWs(); initDisclaimer(); });
})();

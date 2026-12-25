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
    dashboard: ['仪表板', '本机系统环境与 oxctl 运行状态'],
    templates: ['应用模板', '一键部署常用软件为 fnOS 原生应用，支持检查与更新'],
    apps: ['应用管理', '统一管理注入应用、托管服务与登记的系统单元，数据全部留在本机'],
    guard: ['系统控制', '选择外联拦截模式（禁用 / Hosts / Firewall），按分组控制 fnOS 系统服务外联'],
    about: ['关于', '版本信息与从 GitHub 覆盖更新 oxctl']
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
  function showDisclaimer() {
    var m = $('disc-modal');
    if (!m) return;
    m.classList.add('show');
    m.setAttribute('aria-hidden', 'false');
    setTimeout(function () { if ($('disc-ok')) $('disc-ok').focus(); }, 30);
  }
  function closeDisclaimer() {
    var m = $('disc-modal');
    if (!m || !m.classList.contains('show')) return;
    m.classList.remove('show');
    m.setAttribute('aria-hidden', 'true');
    try { localStorage.setItem(DISC_KEY, '1'); } catch (e) { /* ignore */ }
  }
  function initDisclaimer() {
    try { if (!localStorage.getItem(DISC_KEY)) showDisclaimer(); }
    catch (e) { showDisclaimer(); }
  }

  function toast(msg, type, ms) {
    var t = document.createElement('div');
    t.className = 'toast ' + (type || '');
    var d = document.createElement('span'); d.className = 'tdot';
    var s = document.createElement('span'); s.textContent = msg;
    t.appendChild(d); t.appendChild(s);
    $('toast').appendChild(t);
    setTimeout(function () {
      t.style.transition = 'opacity .25s';
      t.style.opacity = '0';
      setTimeout(function () { t.remove(); }, 280);
    }, ms || 3200);
  }
  function showErr(e) { toast(String((e && e.message) || e), 'err'); }
  // 空状态 / 异常状态插画：直接引用 fnOS 同源静态资源 /assets/（不打包进仓库）
  // 注意：文件名带内容哈希，fnOS 前端升级后哈希变化时需同步更新此处；浅/深色按 data-theme 切换。
  var FN_ILL = {
    nodata: { light: '/assets/NoDataLight-CVVKLaiK-CVVKLaiK.svg', dark: '/assets/NoDataDark-ByuJ4E1m-ByuJ4E1m.svg' },
    failed: { light: '/assets/LoadFailedLight-F_oHW3fw-F_oHW3fw.png', dark: '/assets/LoadFailedDark-CQkqR8cb-CQkqR8cb.png' }
  };
  function emptyIll(kind, html) {
    var k = kind === 'failed' ? 'failed' : 'nodata';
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
    var s = S.state, sys = s.system || {}, a = s.app || {};
    $('d-host').textContent = sys.hostname || '—';
    $('d-kernel').textContent = sys.kernel || '—';
    $('d-os').textContent = sys.os || '—';
    $('d-arch').textContent = sys.arch || '—';
    $('d-trim').textContent = sys.trim_version || '—';
    $('d-uptime').innerHTML = fmtUptime(sys.uptime_sec);
    $('d-time').textContent = sys.time || '—';
    $('d-ver').textContent = a.version || '—';
    $('d-datadir').textContent = a.data_dir || '—';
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
      el.innerHTML = emptyIll('nodata', '还没有服务。点上方「添加服务」创建 oxctl 托管的 systemd 单元，或「登记已有服务」接入系统已有单元。');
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
              (v.user ? '<span>用户 <b>' + esc(v.user) + '</b></span>' : '') +
              (v.workdir ? '<span>目录 <b>' + esc(v.workdir) + '</b></span>' : '') +
            '</div>' +
            (v.exec ? '<div class="exec">$ ' + esc(v.exec) + '</div>' : '') +
          '</div>' +
          '<div class="ops">' + ops.join('') + '</div>' +
        '</div>';
    }).join('');
  }

  function renderApps() {
    var s = S.state, el = $('app-list');
    var apps = s.apps || [];
    if ($('app-count')) $('app-count').textContent = apps.length;
    if (!apps.length) {
      el.innerHTML = emptyIll('nodata', '还没有注入应用。点上方「注入应用」把三方应用写入桌面入口与 /oxapp/ 路由。');
      return;
    }
    el.innerHTML = apps.map(function (a) {
      var st = a.status || {}, kind = stKind(st), running = kind === 'running';
      var life = !!(a.unit || a.docker);
      var unitEnabled = st.enabled === 'enabled';
      var ops = [];
      ops.push('<a class="btn sm" href="/oxapp/' + encodeURIComponent(a.name) + '/" target="_blank" rel="noopener">打开</a>');
      if (life) {
        if (running) {
          ops.push('<button class="btn sm" data-app-op="restart" data-key="' + esc(a.name) + '">重启</button>');
          ops.push('<button class="btn sm" data-app-op="stop" data-key="' + esc(a.name) + '">停止</button>');
        } else {
          ops.push('<button class="btn sm primary" data-app-op="start" data-key="' + esc(a.name) + '">启动</button>');
        }
      }
      if (a.unit) {
        if (unitEnabled) ops.push('<button class="btn sm ghost" data-app-op="disable" data-key="' + esc(a.name) + '">取消自启</button>');
        else ops.push('<button class="btn sm ghost" data-app-op="enable" data-key="' + esc(a.name) + '">启用自启</button>');
        ops.push('<button class="btn sm ghost" data-app-logs="' + esc(a.name) + '" data-unit="' + esc(a.unit) + '">日志</button>');
      }
      ops.push('<button class="btn sm danger" data-app-del="' + esc(a.name) + '">移除</button>');
      var dotCls = !life ? 'on' : kind === 'running' ? 'on' : kind === 'failed' ? 'failed' : kind === 'pending' ? 'pending' : 'off';
      var stTag = !life ? '<span class="tag success">已发布</span>'
        : kind === 'running' ? '<span class="tag success">运行中</span>'
        : kind === 'failed' ? '<span class="tag danger">failed</span>'
        : kind === 'missing' ? '<span class="tag danger">目录缺失</span>'
        : '<span class="tag">' + (a.docker ? '已停止' : esc(stLabel(st))) + '</span>';
      var chip = a.docker ? ('compose / ' + esc(a.docker.project)) : ('appcenter / ' + esc(a.name));
      return '' +
        '<div class="svc">' +
          '<span class="sdot ' + dotCls + '"></span>' +
          '<div class="main">' +
            '<div class="head">' +
              '<span class="title">' + esc(a.title) + '</span>' +
              '<span class="chip">' + chip + '</span>' +
              stTag +
              (a.unit ? '<span class="tag primary">' + esc(a.unit) + '</span>'
                : a.docker ? '<span class="tag primary">Docker Compose</span>' : '<span class="tag">无单元</span>') +
            '</div>' +
            (a.desc ? '<div class="desc">' + esc(a.desc) + '</div>' : '') +
            '<div class="meta">' +
              '<span>路由 <b class="mono">' + esc(a.route) + '</b></span>' +
              (a.static ? '<span>静态目录 <b class="mono">' + esc(a.static) + '</b></span>' : '') +
              (a.target ? '<span>上游 <b class="mono">' + esc(a.target) + '</b></span>' : '') +
              (a.unit ? '<span>自启 <b>' + (unitEnabled ? '已启用' : '未启用') + '</b></span>' : '') +
              (st.pid ? '<span>PID <b>' + esc(st.pid) + '</b></span>' : '') +
              (a.docker ? '<span>Compose 文件 <b class="mono">' + esc((a.docker.folder || '') + '/' + (a.docker.config_file || 'docker-compose.yml')) + '</b></span>' : '') +
            '</div>' +
            (a.exec ? '<div class="exec">$ ' + esc(a.exec) + '</div>' : '') +
            (a.entry_source ? '<div class="meta"><span>桌面入口 source=<b class="mono">' + esc(a.entry_source) + '</b> · 已直写 trim_sac.entry（不走 fpk）</span></div>' : '') +
          '</div>' +
          '<div class="ops">' + ops.join('') + '</div>' +
        '</div>';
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
      off: '当前不写 hosts、不下发 nftables；下方分组开关只作记忆，切到 Hosts / Firewall 后生效。',
      hosts: '写入 /etc/hosts：已开启分组的域名 → 0.0.0.0；不启用 nftables。',
      firewall: 'Hosts（/etc/hosts）+ nftables（table ' + (fw.table || 'inet oxctl_guard') + ' 按 IP drop 已开启分组），等级最高。'
    };
    if ($('guard-mode-note')) {
      $('guard-mode-note').textContent = (notes[mode] || '') + (fw.error ? ' nftables 下发失败：' + fw.error : '');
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
            '<div class="gd">' + esc(meta.desc) + '</div>' +
            '<div class="gdetails">' + (meta.domains || []).map(function (d) {
              var note = (meta.details || {})[d] || '';
              return '<div class="gdetail"><span class="chip">' + esc(d) + '</span>' +
                (note ? '<span class="gdn">' + esc(note) + '</span>' : '') + '</div>';
            }).join('') + '</div>' +
            (meta.scope ? '<div class="gscope"><span class="gsk">作用域</span>' + esc(meta.scope) + '</div>' : '') +
            (meta.impact ? '<div class="gimpact">影响：' + esc(meta.impact) + '</div>' : '') +
          '</div>' +
          '<label class="switch" title="切换">' +
            '<input type="checkbox" data-guard="' + esc(k) + '"' + (on ? ' checked' : '') + '>' +
            '<span class="tr"></span>' +
          '</label>' +
        '</div>';
    }).join('');
    if ($('guard-active-tag')) $('guard-active-tag').textContent = '模式：' + (GUARD_MODE_LABELS[mode] || mode) + ' · ' + activeCount + '/' + order.length + ' 组开启';
    $('bak-path').textContent = g.hosts_backup || '—';
    if ($('st-mode')) $('st-mode').textContent = (GUARD_MODE_LABELS[mode] || mode) + '（' + mode + '）';
    $('st-hosts').innerHTML = g.hosts_block && g.hosts_block.length ? g.hosts_block.map(esc).join('<br>') : '<span class="muted">（无拦截条目）</span>';
    var fwEl = $('st-fw');
    if (fwEl) {
      if (mode !== 'firewall') fwEl.textContent = '未启用（当前模式：' + (GUARD_MODE_LABELS[mode] || mode) + '）';
      else if (fw.applied) fwEl.textContent = '已下发（table ' + (fw.table || 'inet oxctl_guard') + '，按 IP drop）';
      else fwEl.textContent = '未下发（' + (fw.error || '无可下发规则或 nft 不可用') + '）';
    }
    var tm = [];
    Object.keys(g.timers || {}).forEach(function (t) {
      var v = g.timers[t];
      tm.push('<div>' + esc(t) + '：<span class="muted">enabled=' + esc(v.enabled) + ' active=' + esc(v.active) + '</span></div>');
    });
    $('st-timers').innerHTML = tm.join('');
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
    if (!list.length) {
      el.innerHTML = emptyIll('nodata', '没有找到应用模板（请确认 <code>/usr/local/oxctl/templates</code> 下存在模板 JSON）');
      $('tpl-checked-at').textContent = '尚未检查上游版本';
      return;
    }
    var checkedAt = '';
    el.innerHTML = list.map(function (t) {
      if (t.checked_at && (!checkedAt || t.checked_at > checkedAt)) checkedAt = t.checked_at;
      var tags = '';
      if (t.installed) {
        tags += '<span class="tag success">已部署 v' + esc(t.installed_version) + '</span>';
        if (t.update_available) tags += '<span class="tag warning">可更新 v' + esc(t.best_version) + '</span>';
      } else {
        tags += '<span class="tag">未部署</span>';
      }
      if (t.latest) tags += '<span class="tag">上游 v' + esc(t.latest) + '</span>';
      else if (t.latest_error) tags += '<span class="tag warning" title="' + esc(t.latest_error) + '">检查失败</span>';

      var ops = [];
      if (!t.installed) {
        ops.push('<button class="btn sm primary" data-tpl-install="' + esc(t.id) + '">部署</button>');
      } else {
        if (t.open_url) ops.push('<a class="btn sm primary" href="' + esc(t.open_url) + '" target="_blank" rel="noopener">打开</a>');
        if (t.update_available) {
          ops.push('<button class="btn sm' + (t.open_url ? '' : ' primary') + '" data-tpl-update="' + esc(t.id) + '">更新到 v' + esc(t.best_version) + '</button>');
        } else {
          ops.push('<button class="btn sm ghost" data-tpl-update="' + esc(t.id) + '">重新部署</button>');
        }
        ops.push('<button class="btn sm danger" data-tpl-rm="' + esc(t.id) + '">卸载</button>');
      }

      var meta = [];
      meta.push('<span>模板 <b>v' + esc(t.version) + '</b></span>');
      if (t.category) meta.push('<span>分类 <b>' + esc(t.category) + '</b></span>');
      meta.push('<span>方式 <b>' + (t.kind === 'docker' ? 'docker compose' : '二进制 + systemd') + '</b></span>');
      if (t.installed && t.app_name) meta.push('<span>应用 <b>' + esc(t.app_name) + '</b></span>');
      if (t.installed && t.kind === 'docker' && t.compose_project) {
        meta.push('<span>Compose 项目 <b>' + esc(t.compose_project) + '</b>' + (t.dockermgr_registered ? '（已登记 fnOS Docker）' : '（未登记 fnOS Docker）') + '</span>');
      }
      if (t.installed && t.inputs_value) {
        Object.keys(t.inputs_value).forEach(function (k) {
          meta.push('<span>' + esc(k) + ' <b>' + esc(t.inputs_value[k]) + '</b></span>');
        });
      }
      if (t.checked_at) meta.push('<span>检查于 <b>' + esc(t.checked_at) + '</b></span>');
      if (t.latest_error) meta.push('<span title="' + esc(t.latest_error) + '">上游检查失败</span>');

      var links = '';
      if (t.homepage) links += '<a href="' + esc(t.homepage) + '" target="_blank" rel="noopener">项目主页</a>';
      if (t.docs) links += '<a href="' + esc(t.docs) + '" target="_blank" rel="noopener">部署文档</a>';

      var dotCls = !t.installed ? 'off' : t.update_available ? 'pending' : 'on';
      return '' +
        '<div class="svc">' +
          '<span class="sdot ' + dotCls + '"></span>' +
          '<div class="main">' +
            '<div class="head">' +
              '<span class="title">' + esc(t.title) + '</span>' +
              '<span class="chip">' + esc(t.id) + '</span>' +
              tags +
            '</div>' +
            (t.desc ? '<div class="desc">' + esc(t.desc) + '</div>' : '') +
            '<div class="meta">' + meta.join('') + '</div>' +
            (links ? '<div class="meta">' + links + '</div>' : '') +
          '</div>' +
          '<div class="ops">' + ops.join('') + '</div>' +
        '</div>';
    }).join('');
    $('tpl-checked-at').textContent = checkedAt ? ('最近检查：' + checkedAt) : '尚未检查上游版本';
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
      return '<div class="uh-title">oxctl 托管与注入的服务</div>' +
        '<div class="uh-empty">当前没有由 oxctl 托管或注入的服务；更新不会影响其他服务。</div>';
    }
    var running = hosted.filter(function (h) { return h.running; }).length;
    return '<div class="uh-title">oxctl 托管与注入的服务（共 ' + hosted.length + ' 个，运行中 ' + running + ' 个）—— 更新时不会被停止，结束后自动核对</div>' +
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
    $('ab-data').textContent = a.data_dir || '—';
    $('ab-checked-at').textContent = u.checked_at ? ('最近检查：' + u.checked_at) : '尚未检查更新';
    var st = [];
    if (!u.checked_at) {
      st.push('<div class="upd-line"><span class="tag">尚未检查更新</span><span class="muted" style="font-size:13px">点击「检查更新」读取 GitHub main 分支最新提交</span></div>');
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
    if (u.mirror) st.push('<div class="upd-sub">上次检查使用加速前缀：<code>' + esc(u.mirror) + '</code></div>');
    if (job.state === 'running' || S.upgrading) {
      st.push('<div class="upd-box warn"><span class="spin"></span>正在覆盖更新 v' + esc(job.from_version || u.current_version || '?') +
        ' → v' + esc(job.to_version || u.latest_version || '?') + '：正在安装并重启 oxctl，面板与 /oxapp 路由会短暂不可用，完成后自动显示结果…</div>');
    } else if (job.state === 'done') {
      var stopped = job.stopped_after || [];
      var wasRunning = (job.hosted_before || []).filter(function (h) { return h.running; }).length;
      if (stopped.length) {
        st.push('<div class="upd-box warn">更新完成（v' + esc(job.from_version || '?') + ' → v' + esc(job.to_version || '?') + '，' + esc(job.finished_at || '') + '），但有 ' + stopped.length + ' 个托管服务更新后未运行：' +
          stopped.map(function (x) { return '<b>' + esc(x.title || x.name) + '</b>' + (x.unit ? '（' + esc(x.unit) + '）' : (x.project ? '（docker · ' + esc(x.project) + '）' : '')); }).join('、') +
          '，请到对应页面检查是否需要手动启动。</div>');
      } else {
        st.push('<div class="upd-box ok">更新完成（v' + esc(job.from_version || '?') + ' → v' + esc(job.to_version || '?') + '，' + esc(job.finished_at || '') + '）；已核对更新前运行中的 ' + wasRunning + ' 个托管服务' +
          (job.hosted_checked ? '，均保持运行。' : '。') + '</div>');
      }
    } else if (job.state === 'failed') {
      st.push('<div class="upd-box err">更新失败：' + esc(job.error || ('install.sh 退出码 ' + (job.rc == null ? '?' : job.rc))) + '（' + esc(job.finished_at || '') + '）</div>');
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
      toast((on ? '已选中分组：' : '已放行：') + S.state.guard.groups[k].label + (off ? '（当前为禁用模式，切换模式后生效）' : ''), 'ok');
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
    if (!html) html = '<div class="col-12 muted" style="font-size:14px">该模板无需额外参数，直接部署即可。</div>';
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
  async function doTplDeploy() {
    var tpl = S.tplCurrent;
    if (!tpl) return;
    var inputs = {};
    document.querySelectorAll('#tpl-modal-inputs [data-tpl-input]').forEach(function (el) {
      inputs[el.getAttribute('data-tpl-input')] = el.value.trim();
    });
    var b = $('btn-tpl-deploy');
    b.disabled = true;
    b.innerHTML = '<span class="spin"></span> 正在部署…';
    $('tpl-modal-tip').textContent = '下载 / 解压或拉取镜像中，可能需要几分钟…';
    try {
      var r = await api('api/templates/' + encodeURIComponent(tpl.id) + '/install', { method: 'POST', body: { inputs: inputs } });
      if (r.warning) toast(r.warning, 'err');
      if (r.notice) toast(r.notice, 'warn', 8000);
      if (!r.warning && !r.notice) toast('已部署：' + tpl.title + ' v' + tpl.version, 'ok');
      closeTplModal();
    } catch (e) {
      showErr(e);
      $('tpl-modal-tip').textContent = String((e && e.message) || e);
    }
    b.disabled = false;
    b.textContent = '部署';
    await load(true);
  }
  async function tplUpdate(id, btn) {
    var tpl = findTpl(id);
    if (!tpl) return;
    var msg = tpl.update_available
      ? ('更新 ' + tpl.title + ' 到 v' + tpl.best_version + ' ？\n将保留数据目录与当前参数，替换程序文件 / 镜像后重启服务。')
      : ('重新部署 ' + tpl.title + ' v' + tpl.version + ' ？\n将保留数据目录与当前参数，重新下载 / 拉取并重启服务。');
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
    if (!confirm('卸载 ' + tpl.title + ' ？\n将移除 fnOS 应用入口、systemd 单元、模板文件，并删除数据目录 /vol1/@appdata/' + tpl.name + '（不可恢复）。')) return;
    try {
      await api('api/templates/' + encodeURIComponent(id), { method: 'DELETE' });
      toast('已卸载：' + tpl.title, 'ok');
    } catch (e) { showErr(e); }
    await load(true);
  }
  // ---------- 事件 ----------
  document.addEventListener('click', function (ev) {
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
      if (!confirm('移除注入应用 ' + t.dataset.appDel + ' ？将删除桌面入口与路由；oxctl 创建的 unit 会一并停止并移除。')) return;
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
      if (!confirm('删除服务 ' + t.dataset.svcDel + ' ？将停止并移除 systemd 单元文件。')) return;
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
        ? '可登记的系统 systemd 服务单元 ' + units.length + ' 个（已登记与 oxctl 自身单元已排除），输入关键字可筛选。'
        : '没有可登记的新单元（系统单元均已登记，或 systemctl 不可用）。';
    } catch (e) {
      tip.textContent = '读取系统单元列表失败，可直接手动输入 unit 名称。';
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
      $('mode-modal-sub').textContent = '将拦截模式从「' + (GUARD_MODE_LABELS[cur] || cur) + '」切换为「' + (GUARD_MODE_LABELS[want] || want) + '」；此警告首次切换时提示一次。';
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
      toast('已关闭全部拦截并还原 hosts / nftables', 'ok');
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
  $('btn-show-disc').onclick = function (e) { if (e) e.preventDefault(); showDisclaimer(); };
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
      '从 GitHub（' + u.repo + ' ' + u.branch + '）下载源码覆盖更新 oxctl？',
      '',
      '当前版本：v' + u.current_version + (u.latest_version ? '；GitHub：v' + u.latest_version + (u.latest_commit ? '（' + u.latest_commit.slice(0, 7) + '）' : '') : ''),
      '下载方式：' + (mirror ? ('经加速前缀 ' + mirror + ' 拼接 GitHub 地址') : '直连 GitHub（未填加速前缀）'),
      '将覆盖 /usr/local/oxctl、systemd 单元、nginx 路由与 CLI；保留 /var/lib/oxctl 数据与已部署应用。',
      '',
      '提醒：更新只重启 oxctl 自身（面板与 /oxapp 路由约 10 秒不可用），不会主动停止 oxctl 寄生服务。'
    ];
    if (hosted.length) {
      lines.push('当前托管/注入服务 ' + hosted.length + ' 个，运行中 ' + running.length + ' 个' +
        (running.length ? '：' + running.map(function (h) { return h.title; }).join('、') : '') + '。');
      lines.push('更新结束后会自动核对它们是否仍在运行；若有被停止，会在「关于」页提示。');
    } else {
      lines.push('当前没有由 oxctl 托管或注入的服务。');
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

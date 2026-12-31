const fs = require('fs'), vm = require('vm');
const path = require('path');
const code = fs.readFileSync(path.join(__dirname, '..', 'htdocs', 'lib', 'MetaPanel.js'), 'utf8');
const captured = [];
function mk() {
  const o = {
    find: () => mk(), html: (h) => { if (h !== undefined) captured.push(String(h)); return o; },
    empty: () => o, hide: () => o,
    show: () => o, append: () => o, addClass: () => o,
    removeClass: () => o, text: () => o, val: () => o, on: () => o, length: 0,
  };
  return o;
}
function jq() { return mk(); }
jq.fn = {};
const ctx = {
  console, $: jq, jQuery: jq,
  Utils: { HHMMSS: () => '' }, UI: { getDemodulator: () => ({}) },
  setTimeout, clearTimeout,
};
vm.createContext(ctx);
vm.runInContext(code, ctx, { filename: 'MetaPanel.js' });

const p = new ctx.DrmMetaPanel({});
p.modes = ['DRM'];
p.frequency = 6030000;
let ind = {};
p.setIndicator = function(name, value) { ind[name] = value; };
p.setText = function() {};
p.setQam = function() {};

function status(extra) {
  const d = {
    mode: 'DRM', tune_frequency: 6030000,
    status: {io:1, time:1, frame:1, fac:1, sdc:1, msc:1},
    signal: {if_level_db: -30, snr_db: 18},
    coding: {sdc_qam: 0, msc_qam: 1, protection_a: 0, protection_b: 0},
    service_list: [{id:'F0C000', label:'CNR_1', is_audio:true,
                    audio_coding:3, protection_mode:'EEP'}],
    media: {program_guide: false, journaline: true, slideshow: false},
  };
  Object.assign(d, extra || {});
  ind = {};
  p.update(d);
  return ind;
}

// 1) 6030 kHz reality: EEP => only B is a valid protection part
let r = status();
console.log('EEP:', JSON.stringify(r));
if (r['prot-a'] !== 0 || r['prot-b'] !== 1) throw new Error('EEP must light B only');
if (r.epg !== 0) throw new Error('EPG should be off when no EPG is signalled');

// 2) UEP => both parts are really used
r = status({service_list:[{id:'F0C000', label:'CNR_1', is_audio:true,
                           audio_coding:3, protection_mode:'UEP'}]});
console.log('UEP:', JSON.stringify(r));
if (r['prot-a'] !== 1 || r['prot-b'] !== 1) throw new Error('UEP must light A and B');

// 3) EPG lights from EPG signalling alone (no MOT EPG object needed)
r = status({media: {program_guide:true, journaline:true, slideshow:false}});
console.log('EPG-SIGNALLED:', JSON.stringify(r));
if (r.epg !== 1) throw new Error('EPG must light from media.program_guide');
if (r.slideshow !== 0) throw new Error('slideshow must stay off');
if (r.journaline !== 1) throw new Error('journaline must stay on');

// 4) Missing protection fields (-1) never light an indicator
r = status({coding: {sdc_qam:0, msc_qam:1, protection_a:-1, protection_b:-1}});
console.log('NO-CODING:', JSON.stringify(r));
if (r['prot-a'] !== 0 || r['prot-b'] !== 0) throw new Error('absent levels must stay off');

// 5) EPG Now/Next directly above the Type line (below the station text line)
const nowMs = Date.now();
const iso = (ms) => new Date(ms).toISOString();
const sched = [
  { title: '新闻和报纸摘要', startTime: iso(nowMs - 10 * 60 * 1000), durationSeconds: 1800 },
  { title: '新闻进行时', startTime: iso(nowMs + 20 * 60 * 1000), durationSeconds: 9000 },
  { title: '正午60分', startTime: iso(nowMs + 170 * 60 * 1000), durationSeconds: 3600 },
];
p.update({ mode: 'DRM', drm_media: 'epg', tune_frequency: 6030000, epg: { programmes: sched } });
r = status({service_list:[{id:'F0C000', label:'CNR_1', is_audio:true, audio_coding:3,
                           protection_mode:'EEP', text:'13825kHz 09:00-15:00 中国之声 华北'}]});
let html = captured[captured.length - 1];
console.log('NOW/NEXT HTML:', html);
if (!html.includes('- Now：') || !html.includes('新闻和报纸摘要'))
  throw new Error('Now line missing');
if (!html.includes('- Next：') || !html.includes('新闻进行时'))
  throw new Error('Next line missing');
const iText = html.indexOf('13825kHz 09:00-15:00');
const iNow = html.indexOf('- Now：');
const iType = html.indexOf('Type:');
if (!(iText < iNow && iNow < iType))
  throw new Error('Now/Next must sit below the text line and above Type');

// 6) A later EIB (no programmes) must not erase the cached schedule
p.update({ mode: 'DRM', drm_media: 'epg', tune_frequency: 6030000, epg: { programmes: [] } });
status({service_list:[{id:'F0C000', label:'CNR_1', is_audio:true, audio_coding:3,
                       protection_mode:'EEP', text:'13825kHz 09:00-15:00 中国之声 华北'}]});
if (!captured[captured.length - 1].includes('- Now：'))
  throw new Error('EIB erased Now/Next');

// 7) Retune clears the schedule
p.update({ mode: 'DRM', tune_frequency: 6000000,
           status: {io:1, time:1, frame:1, fac:1, sdc:1, msc:1},
           signal: {if_level_db: -30, snr_db: 18},
           service_list: [{id:'F0C000', label:'CNR_1', is_audio:true, audio_coding:3,
                           protection_mode:'EEP'}] });
if (captured[captured.length - 1].includes('- Now：'))
  throw new Error('retune kept Now/Next');

// 8) Indicator bar: Audio, EPG, Journaline, Slideshow, Data
const order = ['drm-audio', 'drm-epg', 'drm-journaline', 'drm-slideshow', 'drm-data']
  .map(c => code.indexOf(c));
if (order.some(i => i < 0) || !(order[0] < order[1] && order[1] < order[2] && order[2] < order[3] && order[3] < order[4]))
  throw new Error('indicator order must be Audio, EPG, Journaline, Slideshow, Data');
if (!code.includes('>EPG</span>') || code.includes('>Guide<'))
  throw new Error('GUIDE indicator must be labelled EPG');

// 9) Short service name after the ID, full service name on the next line
r = status({service_list:[{id:'F0C000', label:'CNR_1', is_audio:true, audio_coding:3,
                           protection_mode:'EEP', text:'13825kHz 09:00-15:00 中国之声华东'}],
            station_name: '中央人民广播电台第一套节目', service_name: '中国之声'});
html = captured[captured.length - 1];
console.log('NAME LAYOUT HTML:', html);
if (!html.includes('中国之声'))
  throw new Error('short service name missing from panel');
if (!html.includes('<b>CNR_1</b> (ID: 0xF0C000) <span class="drm-service-name">中国之声</span></div>' +
                   '<div class="drm-station-name">中央人民广播电台第一套节目</div>'))
  throw new Error('short name must follow the ID and full name must be on the next line');
const iFull = html.indexOf('drm-station-name');
const iText2 = html.indexOf('13825kHz 09:00-15:00');
if (!(iFull >= 0 && iFull < iText2))
  throw new Error('full service name must sit above the service text line');

// 10) Retune clears both service names
p.update({ mode: 'DRM', tune_frequency: 6000000,
           status: {io:1, time:1, frame:1, fac:1, sdc:1, msc:1},
           signal: {if_level_db: -30, snr_db: 18},
           service_list: [{id:'F0C000', label:'CNR_1', is_audio:true, audio_coding:3,
                           protection_mode:'EEP'}] });
html = captured[captured.length - 1];
if (html.includes('drm-service-name') || html.includes('drm-station-name'))
  throw new Error('retune kept service names');

console.log('PANEL INDICATOR CHECK OK');

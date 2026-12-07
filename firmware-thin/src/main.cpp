// SPDX-License-Identifier: MIT
// Oscar Orbit Thin-Display Kernel v2.1 (Wi-Fi 无线主通道 + USB 串口备用/配网)
// 极简高清推帧内核：只做三件事——收 Mac 渲染的 466x466 JPEG 校验推屏、上报按键与触摸、执行震动与亮度控制。
// Wi-Fi 凭据与令牌只存在芯片本地 NVS ("oscar-net")，绝不写进源码或 Git。

#include <Arduino.h>
#include <ESPmDNS.h>
#include <M5Unified.h>
#include <utility/M5IOE1_Class.hpp>
#include <Preferences.h>
#include <Update.h>
#include <WiFi.h>
#include <atomic>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <esp_system.h>
#include <freertos/FreeRTOS.h>
#include <freertos/task.h>
#include <soc/rtc_cntl_reg.h>

namespace {

constexpr const char* kFirmwareId = "orbit-thin-v2.8-chg-guard";
constexpr int kPanelSize = 466;
constexpr int kMaxCacheSlots = 12;
constexpr float kOuterRingHitRadius = 178.0f;
constexpr float kPixelRingRadius = 223.5f;  // 紧贴物理圆屏最外缘的像素环半径
constexpr size_t kMaxJpgBytes = 131072;
constexpr uint32_t kFrameReadTimeoutMs = 2500;
constexpr uint32_t kBatteryDimAfterMs = 35000;
constexpr uint32_t kBatterySleepAfterMs = 180000;  // 拔电无操作 3 分钟 AMOLED 真息屏
constexpr uint32_t kTouchReleaseConfirmMs = 45;
constexpr uint32_t kAnimIntervalMs = 20;  // ~50 FPS 局部脏矩形丝滑微动效（每帧仅推 <2ms）
constexpr uint8_t kLocalClickIntensity = 65;
constexpr uint32_t kLocalClickMs = 22;
// 桌面常插电护电池滞回阈值：充到 >=95% 由 M5PM1 芯片级断开充电回路，掉到 <=80% 再恢复，避开 4.2V 满电浮充打嗝与电感低频蜂鸣
constexpr uint8_t kChargeStopPct = 95;
constexpr uint8_t kChargeResumePct = 80;
constexpr uint8_t kChargeDebounceSamples = 2;  // 连续 2 次采样（6 秒）防电压瞬时波动误切
constexpr uint16_t kExtVbusThresholdMv = 4200;

struct DirtyBox {
  bool valid = false;
  int x0 = 0, y0 = 0, x1 = 0, y1 = 0;  // 正立坐标系 [0..465]
  void reset() { valid = false; }
  void include(int px, int py, int pad) {
    const int nx0 = (px - pad) < 0 ? 0 : (px - pad);
    const int ny0 = (py - pad) < 0 ? 0 : (py - pad);
    const int nx1 = (px + pad) > (kPanelSize - 1) ? (kPanelSize - 1) : (px + pad);
    const int ny1 = (py + pad) > (kPanelSize - 1) ? (kPanelSize - 1) : (py + pad);
    if (!valid) {
      valid = true;
      x0 = nx0; y0 = ny0; x1 = nx1; y1 = ny1;
    } else {
      if (nx0 < x0) x0 = nx0;
      if (ny0 < y0) y0 = ny0;
      if (nx1 > x1) x1 = nx1;
      if (ny1 > y1) y1 = ny1;
    }
  }
  void merge(const DirtyBox& o) {
    if (!o.valid) return;
    if (!valid) { *this = o; return; }
    if (o.x0 < x0) x0 = o.x0;
    if (o.y0 < y0) y0 = o.y0;
    if (o.x1 > x1) x1 = o.x1;
    if (o.y1 > y1) y1 = o.y1;
  }
};

M5Canvas canvas(&M5.Display);
M5Canvas decodeCanvas(&M5.Display);  // 独立后台解码画布，绝不污染显示画布
uint8_t* jpgBuf = nullptr;
uint8_t* decodeJpgBuf = nullptr;
bool canvasReady = false;
bool decodeCanvasReady = false;

// Core 0 异步后台 JPEG 解码状态（Core 1 专跑 50 FPS 动画与触控，0 阻塞！）
TaskHandle_t decodeTaskHandle = nullptr;
std::atomic<bool> asyncDecBusy{false};
std::atomic<bool> asyncDecDone{false};
int asyncDecSlot = -1;
int asyncDecTotal = -1;
size_t asyncDecLen = 0;
bool asyncDecOk = false;
bool asyncDecViaWifi = true;
uint32_t asyncDecMs = 0;

// 方案 A：利用 8MB PSRAM 预缓存最多 12 张已解码 466×466 RGB565 卡片，按键与 360° 边缘点选 ~35ms 本地秒切
uint8_t* slotBuf[kMaxCacheSlots]{};
bool slotValid[kMaxCacheSlots]{};
uint8_t slotStatus[kMaxCacheSlots]{};  // 1=WAIT, 2=ERR, 3=SWARM, 4=RUN, 5=DONE, 6=IDLE
DirtyBox prevAnimBox[kMaxCacheSlots]{};
int maxReadySlots = 0;
int slotCount = 0;
int activeSlot = 0;
bool inClockMode = false;
bool inOverrideFrame = false;
uint32_t lastAnimMs = 0;
bool animDirty = false;

uint8_t touchOrient = 3;
uint8_t userBrightness = 140;
bool batteryDimmed = false;
bool screenSleeping = false;
uint8_t batteryPct = 100;
uint16_t batteryMv = 0;
uint16_t vbusMv = 0;
bool extPower = false;             // 是否接通 USB/5V 外接电源（满电停充时仍为 true）
bool charging = false;             // 当前是否正在向电芯充电
bool chargeGuardEnabled = true;    // 默认开启 95%/80% 桌面护电池停充
bool chargePausedByGuard = false;  // 当前是否已由护电策略关闭 CHG_EN
uint8_t chargeHighStreak = 0;
uint8_t chargeLowStreak = 0;

uint32_t framesOk = 0;
uint32_t framesErr = 0;
uint32_t hapticUntilMs = 0;
uint32_t lastActivityMs = 0;
uint32_t lastPowerPollMs = 0;

// Wi-Fi & TCP 无线配置（仅本地 NVS 持久化）
struct NetConfig {
  char ssid[64]{};
  char pass[64]{};
  char host[64]{};
  char mdns[64]{};
  uint16_t port = 4662;
  char tok[48]{};
  bool valid() const { return ssid[0] != '\0' && (host[0] != '\0' || mdns[0] != '\0'); }
};

NetConfig netCfg;
WiFiClient tcpClient;
bool mdnsStarted = false;
uint32_t lastWifiRetryMs = 0;
uint32_t lastTcpRetryMs = 0;
uint32_t lastTcpKeepaliveMs = 0;
uint8_t tcpFailStreak = 0;
char activeHostIp[64]{};

// 触摸追踪（使用 C152 实测可靠的原始 CST820 像素坐标 + 45ms 松手防抖）
bool touchActive = false;
bool touchReleasePending = false;
int16_t rawStartX = -1, rawStartY = -1;
int16_t rawLastX = -1, rawLastY = -1;
uint32_t touchDownMs = 0;
uint32_t touchReleasedAtMs = 0;

// USB 与 TCP 各自独立的命令行缓冲
char usbLine[256]{};
size_t usbLen = 0;
char tcpLine[256]{};
size_t tcpLen = 0;

uint32_t crc32Bytes(const uint8_t* data, size_t len) {
  uint32_t crc = 0xFFFFFFFFu;
  for (size_t i = 0; i < len; ++i) {
    crc ^= data[i];
    for (int b = 0; b < 8; ++b) {
      crc = (crc >> 1) ^ (0xEDB88320u & (0u - (crc & 1u)));
    }
  }
  return ~crc;
}

void copyStr(char* dst, size_t cap, const char* src) {
  if (!dst || cap == 0) return;
  if (!src) { dst[0] = '\0'; return; }
  std::strncpy(dst, src, cap - 1);
  dst[cap - 1] = '\0';
}

void mapTouch(int rawX, int rawY, int& outX, int& outY) {
  int x = rawX, y = rawY;
  if (touchOrient & 4) { const int t = x; x = y; y = t; }
  if (touchOrient & 1) x = 467 - x;
  if (touchOrient & 2) y = 467 - y;
  outX = x < 0 ? 0 : (x > 465 ? 465 : x);
  outY = y < 0 ? 0 : (y > 465 ? 465 : y);
}

void applyBrightness() {
  if (screenSleeping) return;
  const uint8_t b = batteryDimmed ? (userBrightness < 36 ? userBrightness : 36) : userBrightness;
  M5.Display.setBrightness(b);
}

void setHardwareChargeEnabled(bool enable) {
  M5.Power.setBatteryCharge(enable);
  chargePausedByGuard = !enable;
}

void refreshBatteryNow(bool immediateGuard = false) {
  const int16_t vbat = M5.Power.getBatteryVoltage();
  const int16_t vbus = M5.Power.getVBUSVoltage();
  const auto src = M5.Power.M5pm1.getPowerSource();
  const int32_t lvl = M5.Power.getBatteryLevel();

  const bool batteryValid = (vbat >= 2500 && vbat <= 4500 && lvl >= 0 && lvl <= 100);
  if (batteryValid) {
    batteryMv = static_cast<uint16_t>(vbat);
    batteryPct = static_cast<uint8_t>(lvl);
  }
  vbusMv = (vbus > 0) ? static_cast<uint16_t>(vbus) : 0;
  extPower = (src == m5::M5PM1_Class::vin || src == m5::M5PM1_Class::vinout || vbusMv >= kExtVbusThresholdMv);

  // 安全红线：一旦拔掉充电线，必须立刻恢复 M5PM1 CHG_EN=1（因为 M5PM1 关机不断电，确保电池耗尽关机后再插线一定能充）
  if (!extPower || !chargeGuardEnabled) {
    chargeHighStreak = 0;
    chargeLowStreak = 0;
    if (chargePausedByGuard) {
      setHardwareChargeEnabled(true);
    }
  } else if (batteryValid) {
    if (!chargePausedByGuard) {
      chargeLowStreak = 0;
      if (batteryPct >= kChargeStopPct) {
        if (immediateGuard || ++chargeHighStreak >= kChargeDebounceSamples) {
          setHardwareChargeEnabled(false);
          chargeHighStreak = 0;
        }
      } else {
        chargeHighStreak = 0;
      }
    } else {
      chargeHighStreak = 0;
      if (batteryPct <= kChargeResumePct) {
        if (++chargeLowStreak >= kChargeDebounceSamples) {
          setHardwareChargeEnabled(true);
          chargeLowStreak = 0;
        }
      } else {
        chargeLowStreak = 0;
      }
    }
  }

  charging = extPower && !chargePausedByGuard &&
             (M5.Power.isCharging() == m5::Power_Class::is_charging_t::is_charging);
}

bool wakeScreen() {
  lastActivityMs = millis();
  const bool wasSleeping = screenSleeping;
  if (screenSleeping) {
    screenSleeping = false;
    M5.Display.wakeup();
    batteryDimmed = false;
    applyBrightness();
    if (WiFi.status() == WL_CONNECTED) WiFi.setSleep(false);
    // 唤醒后立即从 PSRAM 重刷当前活跃槽，确保屏幕无黑闪
    if (!inClockMode && slotCount > 0 && activeSlot >= 0 && activeSlot < slotCount && slotValid[activeSlot] && slotBuf[activeSlot] && canvasReady) {
      std::memcpy(canvas.getBuffer(), slotBuf[activeSlot], canvas.bufferLength());
      canvas.pushSprite(M5.Display.width() - kPanelSize, M5.Display.height() - kPanelSize);
    }
    return true;
  }
  if (batteryDimmed) {
    batteryDimmed = false;
    applyBrightness();
    if (WiFi.status() == WL_CONNECTED) WiFi.setSleep(false);
  }
  return wasSleeping;
}

void serviceHaptic() {
  if (hapticUntilMs && static_cast<int32_t>(millis() - hapticUntilMs) >= 0) {
    M5.Power.setVibration(0);
    hapticUntilMs = 0;
  }
}

void finishPendingHapticBeforeBlock() {
  if (!hapticUntilMs) return;
  const int32_t rem = static_cast<int32_t>(hapticUntilMs - millis());
  if (rem > 0 && rem <= 120) {
    delay(static_cast<uint32_t>(rem));
  }
  M5.Power.setVibration(0);
  hapticUntilMs = 0;
}

void buzz(uint8_t intensity, uint32_t ms) {
  if (ms == 0 || intensity == 0) return;
  M5.Power.setVibration(intensity);
  hapticUntilMs = millis() + ms;
}

void drawBootBanner(const char* subText) {
  if (!canvasReady) return;
  canvas.setRotation(2);
  canvas.fillScreen(M5.Display.color565(8, 16, 11));
  canvas.drawCircle(233, 233, 212, M5.Display.color565(43, 65, 43));
  canvas.setTextDatum(middle_center);
  canvas.setTextColor(M5.Display.color565(232, 237, 217), M5.Display.color565(8, 16, 11));
  canvas.setFont(&fonts::Font4);
  canvas.drawString("OSCAR ORBIT", 233, 212);
  canvas.setTextColor(M5.Display.color565(160, 182, 145), M5.Display.color565(8, 16, 11));
  canvas.setFont(&fonts::Font2);
  canvas.drawString(subText ? subText : "READY", 233, 254);
  canvas.setRotation(0);
  canvas.pushSprite(M5.Display.width() - kPanelSize, M5.Display.height() - kPanelSize);
}

void loadNetConfig() {
  Preferences prefs;
  if (!prefs.begin("oscar-net", true)) return;
  String s = prefs.getString("ssid", "");
  String p = prefs.getString("pass", "");
  String h = prefs.getString("host", "");
  String m = prefs.getString("mdns", "");
  String t = prefs.getString("tok", "");
  netCfg.port = prefs.getUShort("port", 4662);
  prefs.end();
  copyStr(netCfg.ssid, sizeof(netCfg.ssid), s.c_str());
  copyStr(netCfg.pass, sizeof(netCfg.pass), p.c_str());
  copyStr(netCfg.host, sizeof(netCfg.host), h.c_str());
  copyStr(netCfg.mdns, sizeof(netCfg.mdns), m.c_str());
  copyStr(netCfg.tok, sizeof(netCfg.tok), t.c_str());
  copyStr(activeHostIp, sizeof(activeHostIp), netCfg.host);
}

void saveNetConfig() {
  Preferences prefs;
  if (!prefs.begin("oscar-net", false)) return;
  prefs.putString("ssid", netCfg.ssid);
  prefs.putString("pass", netCfg.pass);
  prefs.putString("host", netCfg.host);
  prefs.putString("mdns", netCfg.mdns);
  prefs.putUShort("port", netCfg.port);
  prefs.putString("tok", netCfg.tok);
  prefs.end();
}

void startWifiConnect() {
  if (!netCfg.valid()) return;
  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);
  // 活跃态禁用 Wi-Fi 省电休眠，彻底消除 200~800ms 发包卡顿与偶发断连
  WiFi.setSleep(false);
  WiFi.begin(netCfg.ssid, netCfg.pass);
  lastWifiRetryMs = millis();
}

int localSectorFromPoint(int x, int y, int total) {
  const int ringN = total > maxReadySlots ? maxReadySlots : total;
  if (ringN <= 0) return -1;
  const float dx = static_cast<float>(x) - 233.0f;
  const float dy = static_cast<float>(y) - 233.0f;
  if (std::hypotf(dx, dy) < kOuterRingHitRadius) return -1;
  float deg = std::atan2(dx, -dy) * (180.0f / 3.14159265f);
  if (deg < 0.0f) deg += 360.0f;
  int idx = static_cast<int>(deg / (360.0f / static_cast<float>(ringN)));
  if (idx < 0) idx = 0;
  if (idx >= ringN) idx = ringN - 1;
  return idx;
}

uint16_t blend565(uint8_t r0, uint8_t g0, uint8_t b0, uint8_t r1, uint8_t g1, uint8_t b1, float t) {
  if (t < 0.0f) t = 0.0f;
  if (t > 1.0f) t = 1.0f;
  const uint8_t r = static_cast<uint8_t>(r0 + (r1 - r0) * t);
  const uint8_t g = static_cast<uint8_t>(g0 + (g1 - g0) * t);
  const uint8_t b = static_cast<uint8_t>(b0 + (b1 - b0) * t);
  return M5.Display.color565(r, g, b);
}

void clearAnimDirtyBoxes() {
  for (int i = 0; i < kMaxCacheSlots; ++i) prevAnimBox[i].reset();
}

void restoreUprightBoxFromPsram(int slot, const DirtyBox& box) {
  if (!box.valid || slot < 0 || slot >= maxReadySlots || !slotBuf[slot] || !canvasReady) return;
  const int rx0 = (kPanelSize - 1) - box.x1;
  const int rx1 = (kPanelSize - 1) - box.x0;
  const int ry0 = (kPanelSize - 1) - box.y1;
  const int ry1 = (kPanelSize - 1) - box.y0;
  uint8_t* dst = reinterpret_cast<uint8_t*>(canvas.getBuffer());
  const uint8_t* src = slotBuf[slot];
  const size_t rowBytes = static_cast<size_t>(rx1 - rx0 + 1) * 2u;
  for (int y = ry0; y <= ry1; ++y) {
    const size_t off = (static_cast<size_t>(y) * kPanelSize + static_cast<size_t>(rx0)) * 2u;
    std::memcpy(dst + off, src + off, rowBytes);
  }
}

void pushUprightBoxToDisplay(const DirtyBox& box) {
  if (!box.valid || !canvasReady) return;
  // 正立框映射回 rotation-0 画布与 CO5300 偶像素边界，仅传输极小脏区（<2ms）
  int rx0 = ((kPanelSize - 1) - box.x1) & ~1;
  int ry0 = ((kPanelSize - 1) - box.y1) & ~1;
  int rx1 = ((kPanelSize - 1) - box.x0) | 1;
  int ry1 = ((kPanelSize - 1) - box.y0) | 1;
  if (rx0 < 0) rx0 = 0;
  if (ry0 < 0) ry0 = 0;
  if (rx1 >= kPanelSize) rx1 = kPanelSize - 1;
  if (ry1 >= kPanelSize) ry1 = kPanelSize - 1;
  const int ox = M5.Display.width() - kPanelSize;
  const int oy = M5.Display.height() - kPanelSize;
  M5.Display.setClipRect(ox + rx0, oy + ry0, rx1 - rx0 + 1, ry1 - ry0 + 1);
  canvas.pushSprite(ox, oy);
  M5.Display.clearClipRect();
}

void drawArcComet(float a0, float a1, float phase01, uint8_t cr, uint8_t cg, uint8_t cb, bool isCur, DirtyBox& dirty) {
  const float span = a1 - a0;
  if (span < 4.0f) return;
  const float pad = span > 12.0f ? 2.6f : 1.0f;
  const float effSpan = span - pad * 2.0f;
  const float headDeg = a0 + pad + phase01 * effSpan;
  float edgeFade = 1.0f;
  if (phase01 < 0.14f) edgeFade = phase01 / 0.14f;
  else if (phase01 > 0.86f) edgeFade = (1.0f - phase01) / 0.14f;

  const float tailSpan = effSpan < 20.0f ? effSpan * 0.45f : 15.0f;
  const int steps = 22;
  const int blockBase = isCur ? 8 : 6;  // 偶数 2x 像素块（贴合 233x233 像素风网格！）

  for (int k = steps; k >= 0; --k) {
    const float u = 1.0f - static_cast<float>(k) / static_cast<float>(steps);
    const float d = headDeg - (1.0f - u) * tailSpan;
    if (d < a0 + pad * 0.4f || d > a1 - pad * 0.4f) continue;
    const float rad = (d - 90.0f) * (3.14159265f / 180.0f);
    // 吸附到 2px 像素网格，呈现刀刻般锐利的 50 FPS 液态像素流光！
    const int px = (static_cast<int>(std::lround(233.0f + kPixelRingRadius * std::cos(rad))) & ~1);
    const int py = (static_cast<int>(std::lround(233.0f + kPixelRingRadius * std::sin(rad))) & ~1);
    const float glow = (u * u) * edgeFade;
    const uint16_t col = blend565(cr, cg, cb, 245, 252, 255, glow * 0.94f);
    const int sz = (u > 0.65f) ? (blockBase + 2) : blockBase;
    const int half = sz / 2;
    canvas.fillRect(px - half, py - half, sz, sz, col);
    dirty.include(px, py, half + 4);
  }
}

void drawArcBreath(float a0, float a1, float breath01, uint8_t cr, uint8_t cg, uint8_t cb, bool isCur, DirtyBox& dirty) {
  const float mid = (a0 + a1) * 0.5f;
  const float halfSpan = (a1 - a0) * 0.34f;
  const int steps = 18;
  const int sz = isCur ? 10 : 6;
  const int half = sz / 2;
  for (int i = 0; i <= steps; ++i) {
    const float u = static_cast<float>(i) / static_cast<float>(steps) * 2.0f - 1.0f;
    const float profile = std::cos(u * 1.5707963f);
    const float deg = mid + u * halfSpan;
    const float rad = (deg - 90.0f) * (3.14159265f / 180.0f);
    const int px = (static_cast<int>(std::lround(233.0f + kPixelRingRadius * std::cos(rad))) & ~1);
    const int py = (static_cast<int>(std::lround(233.0f + kPixelRingRadius * std::sin(rad))) & ~1);
    const uint16_t col = blend565(cr, cg, cb, 255, 250, 232, breath01 * profile * 0.92f);
    canvas.fillRect(px - half, py - half, sz, sz, col);
    dirty.include(px, py, half + 4);
  }
}

uint32_t blitSlotFromPsram(int slot);

bool hasActiveAnimation() {
  if (slotCount <= 0) return false;
  const int n = slotCount > maxReadySlots ? maxReadySlots : slotCount;
  for (int i = 0; i < n; ++i) {
    const uint8_t st = slotStatus[i];
    if (st == 1 || st == 2 || st == 3 || st == 4) return true;
  }
  return false;
}

void pollRingAnimation() {
  if (!canvasReady || screenSleeping || batteryDimmed || inClockMode || inOverrideFrame || touchActive) return;
  if (slotCount <= 0 || activeSlot < 0 || activeSlot >= slotCount || !slotValid[activeSlot] || !slotBuf[activeSlot]) return;

  const bool needAnim = hasActiveAnimation();
  if (!needAnim) {
    if (animDirty) {
      // 所有运行中任务结束，仅还原旧脏区并彻底停帧
      animDirty = false;
      for (int i = 0; i < kMaxCacheSlots; ++i) {
        if (prevAnimBox[i].valid) {
          restoreUprightBoxFromPsram(activeSlot, prevAnimBox[i]);
          pushUprightBoxToDisplay(prevAnimBox[i]);
          prevAnimBox[i].reset();
        }
      }
    }
    return;
  }

  const uint32_t now = millis();
  if (now - lastAnimMs < kAnimIntervalMs) return;
  lastAnimMs = now;

  finishPendingHapticBeforeBlock();
  const int ringN = slotCount > maxReadySlots ? maxReadySlots : slotCount;
  const float gapDeg = ringN > 1 ? 4.6f : 0.0f;
  const float segDeg = 360.0f / static_cast<float>(ringN);

  for (int i = 0; i < ringN; ++i) {
    const uint8_t st = slotStatus[i];
    const bool active = (st == 1 || st == 2 || st == 3 || st == 4);
    if (!active && !prevAnimBox[i].valid) continue;

    // 1. 仅还原该槽上一帧的极小脏区（<0.1ms）
    DirtyBox pushBox = prevAnimBox[i];
    if (prevAnimBox[i].valid) {
      restoreUprightBoxFromPsram(activeSlot, prevAnimBox[i]);
    }

    DirtyBox curBox;
    if (active) {
      canvas.setRotation(2);
      const float a0 = i * segDeg + gapDeg * 0.5f;
      float a1 = (i + 1) * segDeg - gapDeg * 0.5f;
      if (a1 <= a0) a1 = a0 + 2.0f;
      const bool isCur = (i == activeSlot);

      if (st == 4) {
        // 正在运行：50fps 丝滑冰蓝液态流光（顺时针渐显渐隐）
        const uint32_t period = 2000;
        const float p = static_cast<float>((now + static_cast<uint32_t>(i) * 370u) % period) / static_cast<float>(period);
        drawArcComet(a0, a1, p, 112, 183, 255, isCur, curBox);
      } else if (st == 3) {
        // 子代理并行：双道紫罗兰流光同步巡航
        const uint32_t period = 1700;
        const float p1 = static_cast<float>((now + static_cast<uint32_t>(i) * 290u) % period) / static_cast<float>(period);
        const float p2 = std::fmod(p1 + 0.5f, 1.0f);
        drawArcComet(a0, a1, p1, 189, 150, 255, isCur, curBox);
        drawArcComet(a0, a1, p2, 189, 150, 255, isCur, curBox);
      } else if (st == 1) {
        // 等你回复：温暖琥珀柔光呼吸
        const float b = 0.5f + 0.5f * std::sin(static_cast<float>(now) * (6.2831853f / 1600.0f));
        drawArcBreath(a0, a1, b, 248, 197, 107, isCur, curBox);
      } else if (st == 2) {
        // 执行异常：珊瑚红柔光呼吸
        const float b = 0.5f + 0.5f * std::sin(static_cast<float>(now) * (6.2831853f / 1200.0f));
        drawArcBreath(a0, a1, b, 244, 124, 124, isCur, curBox);
      }
      canvas.setRotation(0);
    }

    // 2. 仅把「旧脏区 ∪ 新脏区」推给 CO5300（通常 <2ms，真正实现 50 FPS）
    pushBox.merge(curBox);
    pushUprightBoxToDisplay(pushBox);
    prevAnimBox[i] = curBox;
  }
  animDirty = true;
}

uint32_t blitSlotFromPsram(int slot) {
  if (!canvasReady || slot < 0 || slot >= maxReadySlots || !slotValid[slot] || !slotBuf[slot]) return 0;
  finishPendingHapticBeforeBlock();
  clearAnimDirtyBoxes();
  const uint32_t t0 = millis();
  std::memcpy(canvas.getBuffer(), slotBuf[slot], canvas.bufferLength());
  canvas.pushSprite(M5.Display.width() - kPanelSize, M5.Display.height() - kPanelSize);
  ++framesOk;
  return millis() - t0;
}

void sendInfoLine(Stream& out, const char* linkName) {
  const int rssi = WiFi.status() == WL_CONNECTED ? WiFi.RSSI() : 0;
  const String ip = WiFi.status() == WL_CONNECTED ? WiFi.localIP().toString() : "";
  out.printf(
      "I {\"fw\":\"%s\",\"link\":\"%s\",\"ip\":\"%s\",\"rssi\":%d,\"w\":%d,\"h\":%d,\"batt\":%u,\"chg\":%d,\"ext\":%d,\"actChg\":%d,\"chgGuard\":%d,\"vbat\":%u,\"vbus\":%u,\"ori\":%u,\"slots\":%d,\"frames\":%lu,\"errs\":%lu}\n",
      kFirmwareId, linkName, ip.c_str(), rssi,
      M5.Display.width(), M5.Display.height(),
      batteryPct, extPower ? 1 : 0, extPower ? 1 : 0, charging ? 1 : 0,
      chargePausedByGuard ? 1 : 0, batteryMv, vbusMv, touchOrient, maxReadySlots,
      static_cast<unsigned long>(framesOk), static_cast<unsigned long>(framesErr));
}

void emitEvent(const char* line) {
  // 无线优先：TCP 在线则直发 Wi-Fi，同时若插着 USB 也同步回传（Mac 端按链路去重）
  if (tcpClient.connected()) {
    tcpClient.println(line);
  } else {
    Serial.println(line);
  }
}

bool readExactJpg(Stream& io, size_t expectedLen, uint32_t expectedCrc, const char* errPrefix) {
  if (!jpgBuf || !canvasReady || expectedLen == 0 || expectedLen > kMaxJpgBytes) {
    ++framesErr;
    io.printf("%s size\n", errPrefix);
    return false;
  }
  size_t got = 0;
  const uint32_t startMs = millis();
  while (got < expectedLen) {
    serviceHaptic();
    const int avail = io.available();
    if (avail > 0) {
      const size_t want = expectedLen - got;
      const size_t chunk = static_cast<size_t>(avail) < want ? static_cast<size_t>(avail) : want;
      const size_t n = io.readBytes(jpgBuf + got, chunk);
      got += n;
    } else {
      if (millis() - startMs > kFrameReadTimeoutMs) {
        ++framesErr;
        io.printf("%s timeout %lu/%lu\n", errPrefix, static_cast<unsigned long>(got), static_cast<unsigned long>(expectedLen));
        return false;
      }
      delay(1);
    }
  }
  const uint32_t actualCrc = crc32Bytes(jpgBuf, expectedLen);
  if (actualCrc != expectedCrc) {
    ++framesErr;
    io.printf("%s crc %08lx!=%08lx\n", errPrefix, static_cast<unsigned long>(actualCrc), static_cast<unsigned long>(expectedCrc));
    return false;
  }
  return true;
}

void handleFrameUpload(Stream& io, size_t expectedLen, uint32_t expectedCrc, int clockFlag) {
  if (!readExactJpg(io, expectedLen, expectedCrc, "FERR")) return;

  // 进入 150ms 解码前必须确保马达已经关闭，彻底杜绝推帧拖长震动
  finishPendingHapticBeforeBlock();

  const uint32_t t0 = millis();
  canvas.setRotation(0);
  const bool decoded = canvas.drawJpg(jpgBuf, expectedLen, 0, 0);
  const uint32_t t1 = millis();
  if (!decoded) {
    ++framesErr;
    io.println("FERR jpg");
    return;
  }

  inClockMode = (clockFlag != 0);
  inOverrideFrame = true;
  animDirty = false;
  clearAnimDirtyBoxes();
  uint32_t pushMs = 0;
  if (!screenSleeping) {
    const uint32_t p0 = millis();
    canvas.pushSprite(M5.Display.width() - kPanelSize, M5.Display.height() - kPanelSize);
    pushMs = millis() - p0;
  }
  ++framesOk;
  io.printf("FOK %lu %lu\n", static_cast<unsigned long>(t1 - t0), static_cast<unsigned long>(pushMs));
}

void decodeWorkerTask(void* /*arg*/) {
  for (;;) {
    ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
    const uint32_t t0 = millis();
    decodeCanvas.setRotation(0);
    const bool ok = decodeCanvas.drawJpg(decodeJpgBuf, asyncDecLen, 0, 0);
    asyncDecMs = millis() - t0;
    if (ok && asyncDecSlot >= 0 && asyncDecSlot < maxReadySlots && slotBuf[asyncDecSlot]) {
      std::memcpy(slotBuf[asyncDecSlot], decodeCanvas.getBuffer(), decodeCanvas.bufferLength());
      asyncDecOk = true;
    } else {
      asyncDecOk = false;
    }
    asyncDecDone.store(true, std::memory_order_release);
  }
}

void pollAsyncDecodeResult() {
  if (!asyncDecDone.load(std::memory_order_acquire)) return;
  asyncDecDone.store(false, std::memory_order_release);
  const int slot = asyncDecSlot;
  const int total = asyncDecTotal;
  const bool ok = asyncDecOk;
  const uint32_t decMs = asyncDecMs;
  const bool viaWifi = asyncDecViaWifi;
  asyncDecBusy.store(false, std::memory_order_release);

  Stream* out = (viaWifi && tcpClient.connected()) ? static_cast<Stream*>(&tcpClient) : static_cast<Stream*>(&Serial);
  if (!ok) {
    ++framesErr;
    out->println("CERR jpg");
    return;
  }

  slotValid[slot] = true;
  if (total >= 0) {
    const int capped = total > maxReadySlots ? maxReadySlots : total;
    for (int i = capped; i < maxReadySlots; ++i) slotValid[i] = false;
    slotCount = capped;
    if (activeSlot >= slotCount && slotCount > 0) activeSlot = slotCount - 1;
  }

  uint32_t pushMs = 0;
  if (!screenSleeping && !inClockMode && !inOverrideFrame && slot == activeSlot) {
    pushMs = blitSlotFromPsram(slot);
    animDirty = false;
  }
  out->printf("COK %d %lu %lu\n", slot, static_cast<unsigned long>(decMs), static_cast<unsigned long>(pushMs));
}

void handleCacheSlotUpload(Stream& io, const char* linkName, int slot, int total, size_t expectedLen, uint32_t expectedCrc) {
  if (!readExactJpg(io, expectedLen, expectedCrc, "CERR")) return;
  if (slot < 0 || slot >= maxReadySlots || !slotBuf[slot]) {
    io.printf("CERR slot %d\n", slot);
    return;
  }

  // 若 Core 0 独立解码器可用且空闲，直接异步交给 Core 0 解码，Core 1 立刻返回继续跑 50 FPS 流光！
  if (decodeCanvasReady && decodeJpgBuf && decodeTaskHandle && !asyncDecBusy.load(std::memory_order_acquire)) {
    std::memcpy(decodeJpgBuf, jpgBuf, expectedLen);
    asyncDecSlot = slot;
    asyncDecTotal = total;
    asyncDecLen = expectedLen;
    asyncDecViaWifi = (linkName && std::strcmp(linkName, "wifi") == 0);
    asyncDecDone.store(false, std::memory_order_release);
    asyncDecBusy.store(true, std::memory_order_release);
    xTaskNotifyGive(decodeTaskHandle);
    return;
  }

  // 兜底同步路径（使用独立 decodeCanvas 或恢复主画布，绝不残留串帧脏像素）
  finishPendingHapticBeforeBlock();
  const uint32_t t0 = millis();
  M5Canvas& targetCanvas = decodeCanvasReady ? decodeCanvas : canvas;
  targetCanvas.setRotation(0);
  const bool decoded = targetCanvas.drawJpg(jpgBuf, expectedLen, 0, 0);
  const uint32_t t1 = millis();
  if (!decoded) {
    ++framesErr;
    io.println("CERR jpg");
    return;
  }

  std::memcpy(slotBuf[slot], targetCanvas.getBuffer(), targetCanvas.bufferLength());
  slotValid[slot] = true;
  if (total >= 0) {
    const int capped = total > maxReadySlots ? maxReadySlots : total;
    for (int i = capped; i < maxReadySlots; ++i) slotValid[i] = false;
    slotCount = capped;
    if (activeSlot >= slotCount && slotCount > 0) activeSlot = slotCount - 1;
  }

  uint32_t pushMs = 0;
  if (!screenSleeping && !inClockMode && !inOverrideFrame && slot == activeSlot) {
    pushMs = blitSlotFromPsram(slot);
    animDirty = false;
  } else if (!decodeCanvasReady && slotValid[activeSlot] && slotBuf[activeSlot]) {
    std::memcpy(canvas.getBuffer(), slotBuf[activeSlot], canvas.bufferLength());
    clearAnimDirtyBoxes();
  }
  io.printf("COK %d %lu %lu\n", slot, static_cast<unsigned long>(t1 - t0), static_cast<unsigned long>(pushMs));
}

void handleSlotSwitch(Stream& io, int slot, int total) {
  if (total >= 0) {
    const int capped = total > maxReadySlots ? maxReadySlots : total;
    for (int i = capped; i < maxReadySlots; ++i) slotValid[i] = false;
    slotCount = capped;
  }
  if (slot < 0 || slot >= maxReadySlots || !slotValid[slot]) {
    io.printf("SMISS %d\n", slot);
    return;
  }
  inClockMode = false;
  inOverrideFrame = false;
  animDirty = false;
  activeSlot = slot;
  const uint32_t pushMs = screenSleeping ? 0 : blitSlotFromPsram(slot);
  io.printf("SOK %d %lu\n", slot, static_cast<unsigned long>(pushMs));
}

void handleAnimStatuses(Stream& io, const char* digits) {
  int n = 0;
  while (digits && digits[n] && n < kMaxCacheSlots) {
    const char c = digits[n];
    slotStatus[n] = (c >= '0' && c <= '9') ? static_cast<uint8_t>(c - '0') : 6;
    ++n;
  }
  for (int i = n; i < kMaxCacheSlots; ++i) slotStatus[i] = 6;
  io.println("AOK");
}

void handleOtaUpload(Stream& io, size_t totalLen, uint32_t expectedCrc) {
  wakeScreen();
  finishPendingHapticBeforeBlock();
  const uint32_t wait0 = millis();
  while (asyncDecBusy.load(std::memory_order_acquire) && (millis() - wait0) < 1000) delay(2);
  if (totalLen < 65536 || totalLen > 6200000) {
    io.println("OTAERR size");
    return;
  }
  drawBootBanner("WI-FI OTA UPDATING...");
  if (!Update.begin(totalLen, U_FLASH)) {
    io.printf("OTAERR begin %u\n", Update.getError());
    return;
  }
  uint8_t buf[2048];
  size_t got = 0;
  uint32_t crc = 0xFFFFFFFFu;
  uint32_t lastRxMs = millis();
  while (got < totalLen) {
    yield();
    const int avail = io.available();
    if (avail > 0) {
      const size_t want = totalLen - got;
      const size_t chunk = static_cast<size_t>(avail) < sizeof(buf) ? static_cast<size_t>(avail) : sizeof(buf);
      const size_t toRead = chunk < want ? chunk : want;
      const size_t n = io.readBytes(buf, toRead);
      if (n > 0) {
        if (Update.write(buf, n) != n) {
          Update.abort();
          io.println("OTAERR write");
          return;
        }
        for (size_t i = 0; i < n; ++i) {
          crc ^= buf[i];
          for (int b = 0; b < 8; ++b) {
            crc = (crc >> 1) ^ (0xEDB88320u & (0u - (crc & 1u)));
          }
        }
        got += n;
        lastRxMs = millis();
      }
    } else {
      if (millis() - lastRxMs > 8000) {
        Update.abort();
        io.printf("OTAERR timeout %lu/%lu\n", static_cast<unsigned long>(got), static_cast<unsigned long>(totalLen));
        return;
      }
      delay(1);
    }
  }
  const uint32_t actualCrc = ~crc;
  if (actualCrc != expectedCrc) {
    Update.abort();
    io.printf("OTAERR crc %08lx!=%08lx\n", static_cast<unsigned long>(actualCrc), static_cast<unsigned long>(expectedCrc));
    return;
  }
  if (!Update.end(true)) {
    io.printf("OTAERR end %u\n", Update.getError());
    return;
  }
  drawBootBanner("OTA OK · REBOOTING");
  io.println("OTAOK");
  io.flush();
  setHardwareChargeEnabled(true);  // 重启前恢复默认充电使能
  delay(250);
  esp_restart();
}

void handleNetProvision(const char* args, Stream& io) {
  // 格式：NET <ssid>\t<pass>\t<host>\t<mdns>\t<port>\t<tok>
  char buf[240]{};
  copyStr(buf, sizeof(buf), args);
  char* fields[6]{};
  int n = 0;
  char* cur = buf;
  while (n < 6) {
    fields[n++] = cur;
    char* sep = std::strchr(cur, '\t');
    if (!sep) break;
    *sep = '\0';
    cur = sep + 1;
  }
  if (n < 6 || fields[0][0] == '\0') {
    io.println("NETERR args");
    return;
  }
  copyStr(netCfg.ssid, sizeof(netCfg.ssid), fields[0]);
  copyStr(netCfg.pass, sizeof(netCfg.pass), fields[1]);
  copyStr(netCfg.host, sizeof(netCfg.host), fields[2]);
  copyStr(netCfg.mdns, sizeof(netCfg.mdns), fields[3]);
  netCfg.port = static_cast<uint16_t>(std::atoi(fields[4]) > 0 ? std::atoi(fields[4]) : 4662);
  copyStr(netCfg.tok, sizeof(netCfg.tok), fields[5]);
  copyStr(activeHostIp, sizeof(activeHostIp), netCfg.host);
  saveNetConfig();

  if (tcpClient.connected()) tcpClient.stop();
  WiFi.disconnect(false);
  startWifiConnect();
  io.println("NETOK");
}

void handleCommand(Stream& io, const char* linkName, const char* line) {
  if (!line || !line[0]) return;

  if (line[0] == 'A' && line[1] == ' ') {
    handleAnimStatuses(io, line + 2);
    return;
  }

  if (line[0] == 'C' && line[1] == ' ') {
    int slot = -1, total = -1;
    unsigned long len = 0, crc = 0;
    if (std::sscanf(line + 2, "%d %d %lu %lx", &slot, &total, &len, &crc) == 4) {
      handleCacheSlotUpload(io, linkName, slot, total, static_cast<size_t>(len), static_cast<uint32_t>(crc));
    } else {
      io.println("CERR hdr");
    }
    return;
  }

  if (line[0] == 'S' && line[1] == ' ') {
    int slot = -1, total = -1;
    const int parsed = std::sscanf(line + 2, "%d %d", &slot, &total);
    if (parsed >= 1) {
      handleSlotSwitch(io, slot, parsed >= 2 ? total : -1);
    } else {
      io.println("SERR hdr");
    }
    return;
  }

  if (line[0] == 'F' && line[1] == ' ') {
    unsigned long len = 0, crc = 0;
    int clockFlag = 0;
    const int parsed = std::sscanf(line + 2, "%lu %lx %d", &len, &crc, &clockFlag);
    if (parsed >= 2) {
      handleFrameUpload(io, static_cast<size_t>(len), static_cast<uint32_t>(crc), parsed >= 3 ? clockFlag : 0);
    } else {
      ++framesErr;
      io.println("FERR hdr");
    }
    return;
  }

  if (line[0] == 'H' && line[1] == ' ') {
    int intensity = 120, ms = 30;
    if (std::sscanf(line + 2, "%d %d", &intensity, &ms) >= 1) {
      intensity = intensity < 0 ? 0 : (intensity > 255 ? 255 : intensity);
      ms = ms < 0 ? 0 : (ms > 300 ? 300 : ms);
      wakeScreen();
      buzz(static_cast<uint8_t>(intensity), static_cast<uint32_t>(ms));
      io.println("HOK");
    }
    return;
  }

  if (line[0] == 'B' && line[1] == ' ') {
    int b = std::atoi(line + 2);
    userBrightness = static_cast<uint8_t>(b < 10 ? 10 : (b > 255 ? 255 : b));
    batteryDimmed = false;
    applyBrightness();
    io.println("BOK");
    return;
  }

  if (line[0] == 'O' && line[1] == ' ') {
    int ori = std::atoi(line + 2);
    if (ori >= 0 && ori < 8) {
      touchOrient = static_cast<uint8_t>(ori);
      Preferences prefs;
      if (prefs.begin("oscar-screen", false)) {
        prefs.putUChar("touch-orient", touchOrient);
        prefs.end();
      }
      io.println("OOK");
    }
    return;
  }

  if (std::strncmp(line, "OTA ", 4) == 0) {
    unsigned long len = 0, crc = 0;
    if (std::sscanf(line + 4, "%lu %lx", &len, &crc) == 2) {
      handleOtaUpload(io, static_cast<size_t>(len), static_cast<uint32_t>(crc));
    } else {
      io.println("OTAERR hdr");
    }
    return;
  }

  if (std::strncmp(line, "NET ", 4) == 0) {
    handleNetProvision(line + 4, io);
    return;
  }

  if (std::strcmp(line, "WIFI?") == 0) {
    const bool wOk = WiFi.status() == WL_CONNECTED;
    io.printf("WIFI {\"ok\":%d,\"ssid\":\"%s\",\"ip\":\"%s\",\"rssi\":%d,\"tcp\":%d,\"host\":\"%s\"}\n",
              wOk ? 1 : 0, netCfg.ssid, wOk ? WiFi.localIP().toString().c_str() : "",
              wOk ? WiFi.RSSI() : 0, tcpClient.connected() ? 1 : 0, activeHostIp);
    return;
  }

  if (std::strcmp(line, "I") == 0 || std::strcmp(line, "INFO") == 0) {
    sendInfoLine(io, linkName);
    return;
  }

  if (std::strcmp(line, "PING") == 0) {
    io.printf("PONG %s\n", kFirmwareId);
    return;
  }

  if (std::strncmp(line, "CHG ", 4) == 0) {
    const char* arg = line + 4;
    if (std::strcmp(arg, "AUTO") == 0) {
      chargeGuardEnabled = true;
      chargeHighStreak = 0;
      chargeLowStreak = 0;
      refreshBatteryNow(true);
      io.printf("CHGOK AUTO guard=%d\n", chargePausedByGuard ? 1 : 0);
    } else if (std::strcmp(arg, "ON") == 0 || std::strcmp(arg, "1") == 0) {
      chargeGuardEnabled = false;
      setHardwareChargeEnabled(true);
      refreshBatteryNow(false);
      io.println("CHGOK ON");
    } else if (std::strcmp(arg, "OFF") == 0 || std::strcmp(arg, "0") == 0) {
      chargeGuardEnabled = true;
      if (extPower) setHardwareChargeEnabled(false);
      refreshBatteryNow(false);
      io.printf("CHGOK OFF guard=%d\n", chargePausedByGuard ? 1 : 0);
    } else {
      io.println("CHGERR arg");
    }
    return;
  }

  if (std::strcmp(line, "BOOTLOADER") == 0) {
    io.println("OK BOOTLOADER");
    io.flush();
    setHardwareChargeEnabled(true);
    REG_WRITE(RTC_CNTL_OPTION1_REG, RTC_CNTL_FORCE_DOWNLOAD_BOOT);
    delay(40);
    esp_restart();
  }
}

void pollStream(Stream& io, const char* linkName, char* buf, size_t cap, size_t& len) {
  while (io.available() > 0) {
    const char c = static_cast<char>(io.read());
    if (c == '\r') continue;
    if (c == '\n') {
      buf[len] = '\0';
      if (len > 0) handleCommand(io, linkName, buf);
      len = 0;
    } else if (len < cap - 1) {
      buf[len++] = c;
    } else {
      len = 0;
    }
  }
}

void pollWifiAndTcp() {
  if (!netCfg.valid()) return;
  const uint32_t now = millis();

  if (WiFi.status() != WL_CONNECTED) {
    if (tcpClient.connected()) tcpClient.stop();
    if (now - lastWifiRetryMs >= 8000) {
      startWifiConnect();
    }
    return;
  }

  if (!mdnsStarted) {
    mdnsStarted = MDNS.begin("oscar-orbit-watch");
  }

  if (!tcpClient.connected()) {
    if (now - lastTcpRetryMs < 2500) return;
    lastTcpRetryMs = now;

    // 连续 2 次连不上缓存 IP 时，通过 mDNS 重新解析 Mac mini 最新局域网 IP
    if ((activeHostIp[0] == '\0' || tcpFailStreak >= 2) && netCfg.mdns[0] != '\0' && mdnsStarted) {
      const IPAddress resolved = MDNS.queryHost(netCfg.mdns, 1200);
      if (resolved != IPAddress(0, 0, 0, 0)) {
        copyStr(activeHostIp, sizeof(activeHostIp), resolved.toString().c_str());
        tcpFailStreak = 0;
      }
    }

    const char* target = activeHostIp[0] ? activeHostIp : netCfg.host;
    if (target[0] && tcpClient.connect(target, netCfg.port, 1200)) {
      tcpClient.setNoDelay(true);
      tcpFailStreak = 0;
      tcpLen = 0;
      if (netCfg.tok[0]) tcpClient.printf("AUTH %s\n", netCfg.tok);
      sendInfoLine(tcpClient, "wifi");
      lastTcpKeepaliveMs = now;
    } else {
      ++tcpFailStreak;
    }
    return;
  }

  pollStream(tcpClient, "wifi", tcpLine, sizeof(tcpLine), tcpLen);

  // 每 25 秒回报一次电量和信号心跳
  if (now - lastTcpKeepaliveMs >= 25000) {
    lastTcpKeepaliveMs = now;
    sendInfoLine(tcpClient, "wifi");
  }
}

void pollInputs() {
  const uint32_t now = millis();
  if (M5.BtnB.wasPressed()) {
    const bool woke = wakeScreen();
    if (woke) {
      buzz(kLocalClickIntensity, kLocalClickMs);
    } else if (!inClockMode && slotCount > 1) {
      const int next = (activeSlot + 1) % slotCount;
      if (slotValid[next]) {
        activeSlot = next;
        inOverrideFrame = false;
        animDirty = false;
        blitSlotFromPsram(next);
        buzz(kLocalClickIntensity, kLocalClickMs);
        char ev[24]{};
        std::snprintf(ev, sizeof(ev), "K L %d", next);
        emitEvent(ev);
      } else {
        buzz(kLocalClickIntensity, kLocalClickMs);
        emitEvent("K L");
      }
    } else {
      buzz(kLocalClickIntensity, kLocalClickMs);
      emitEvent("K L");
    }
  }
  if (M5.BtnA.wasPressed()) {
    const bool woke = wakeScreen();
    if (woke) {
      buzz(kLocalClickIntensity, kLocalClickMs);
    } else if (!inClockMode && slotCount > 1) {
      const int prev = (activeSlot + slotCount - 1) % slotCount;
      if (slotValid[prev]) {
        activeSlot = prev;
        inOverrideFrame = false;
        animDirty = false;
        blitSlotFromPsram(prev);
        buzz(kLocalClickIntensity, kLocalClickMs);
        char ev[24]{};
        std::snprintf(ev, sizeof(ev), "K R %d", prev);
        emitEvent(ev);
      } else {
        buzz(kLocalClickIntensity, kLocalClickMs);
        emitEvent("K R");
      }
    } else {
      buzz(kLocalClickIntensity, kLocalClickMs);
      emitEvent("K R");
    }
  }

  // 直接读同一轮 M5.update 缓存的原始 CST820 坐标 + 45ms 松手防抖
  const auto td = M5.Touch.getDetail();
  const auto raw = M5.Touch.getTouchPointRaw();
  const bool pressed = td.isPressed() && raw.x >= 0 && raw.x <= 480 && raw.y >= 0 && raw.y <= 480;

  if (pressed) {
    touchReleasePending = false;
    if (!touchActive) {
      touchActive = true;
      rawStartX = raw.x;
      rawStartY = raw.y;
      rawLastX = raw.x;
      rawLastY = raw.y;
      touchDownMs = now;
    } else {
      rawLastX = raw.x;
      rawLastY = raw.y;
    }
  } else if (touchActive) {
    if (!touchReleasePending) {
      touchReleasePending = true;
      touchReleasedAtMs = now;
    } else if (static_cast<uint32_t>(now - touchReleasedAtMs) >= kTouchReleaseConfirmMs) {
      touchActive = false;
      touchReleasePending = false;
      // 息屏状态下首次轻点只负责点亮屏幕，不误触底部/边缘操作
      if (wakeScreen()) {
        buzz(kLocalClickIntensity, kLocalClickMs);
        return;
      }
      int sx = 0, sy = 0, ex = 0, ey = 0;
      mapTouch(rawStartX, rawStartY, sx, sy);
      mapTouch(rawLastX, rawLastY, ex, ey);
      const uint32_t dur = touchReleasedAtMs >= touchDownMs ? (touchReleasedAtMs - touchDownMs) : 0;

      // 360° 外圈边缘点选或表盘唤醒：若 PSRAM 已预缓存，零网络等待 ~35ms 本地秒切！
      int localShown = -1;
      if (inClockMode) {
        if (slotCount > 0 && activeSlot >= 0 && activeSlot < slotCount && slotValid[activeSlot]) {
          inClockMode = false;
          inOverrideFrame = false;
          animDirty = false;
          blitSlotFromPsram(activeSlot);
          localShown = activeSlot;
        }
      } else if (slotCount > 0) {
        const int sec = localSectorFromPoint(ex, ey, slotCount);
        if (sec >= 0 && slotValid[sec]) {
          activeSlot = sec;
          inOverrideFrame = false;
          animDirty = false;
          blitSlotFromPsram(sec);
          localShown = sec;
        }
      }

      buzz(kLocalClickIntensity, kLocalClickMs);
      char ev[80]{};
      if (localShown >= 0) {
        std::snprintf(ev, sizeof(ev), "T %d %d %d %d %lu %d", ex, ey, sx, sy, static_cast<unsigned long>(dur), localShown);
      } else {
        std::snprintf(ev, sizeof(ev), "T %d %d %d %d %lu", ex, ey, sx, sy, static_cast<unsigned long>(dur));
      }
      emitEvent(ev);
    }
  }
}

void pollPower() {
  const uint32_t now = millis();
  serviceHaptic();
  if (now - lastPowerPollMs >= 3000) {
    lastPowerPollMs = now;
    const bool prevExt = extPower;
    const bool prevChg = charging;
    const bool prevGuard = chargePausedByGuard;
    const uint8_t prevPct = batteryPct;
    refreshBatteryNow(false);
    // 插拔充电线、护电停充切换或电量变化时 3 秒内立刻上报 Mac，闪电图标即时响应
    if ((extPower != prevExt || charging != prevChg || chargePausedByGuard != prevGuard || batteryPct != prevPct) &&
        tcpClient.connected()) {
      sendInfoLine(tcpClient, "wifi");
      lastTcpKeepaliveMs = now;
    }
  }
  const uint32_t idleMs = now - lastActivityMs;
  if (!extPower && !batteryDimmed && idleMs > kBatteryDimAfterMs) {
    batteryDimmed = true;
    applyBrightness();
    if (WiFi.status() == WL_CONNECTED) WiFi.setSleep(WIFI_PS_MIN_MODEM);
  }
  if (!extPower && !screenSleeping && idleMs > kBatterySleepAfterMs) {
    screenSleeping = true;
    M5.Display.setBrightness(0);
    M5.Display.sleep();
    if (WiFi.status() == WL_CONNECTED) WiFi.setSleep(WIFI_PS_MIN_MODEM);
  }
  if (extPower && (batteryDimmed || screenSleeping)) {
    wakeScreen();
  }
}

}  // namespace

void setup() {
  auto cfg = M5.config();
  cfg.clear_display = true;
  cfg.internal_spk = false;
  cfg.internal_mic = false;
  M5.begin(cfg);

  M5.Display.setRotation(0);
  if (M5.Display.panel()->getTouch()) {
    float identity[6] = {1, 0, 0, 0, 1, 0};
    M5.Display.panel()->setCalibrateAffine(identity);
  }

  Preferences prefs;
  if (prefs.begin("oscar-screen", true)) {
    const uint8_t savedOri = prefs.getUChar("touch-orient", 3);
    if (savedOri < 8) touchOrient = savedOri;
    prefs.end();
  }

  loadNetConfig();
  // 开机先强制关闭未使用的音频电源/功放与马达电平，并先恢复默认充电使能，再按真实电压评估 95%/80% 桌面护电停充
  if (M5.getBoard() == m5::board_t::board_M5StopWatch) {
    auto& ioe1 = M5.getIOExpander(0);
    ioe1.digitalWrite(m5::M5IOE1_Class::gpio10, false);  // 扬声器功放 PA 关断
    ioe1.digitalWrite(m5::M5IOE1_Class::gpio3, false);   // ES8311 音频电源关断
    ioe1.digitalWrite(m5::M5IOE1_Class::gpio9, false);   // 马达 GPIO 锁低
    M5.Power.setVibration(0);
  }
  setHardwareChargeEnabled(true);
  refreshBatteryNow(true);  // 开机首帧即读取真实电量、外接供电并应用 95% 护电停充，绝不先报假 100%
  applyBrightness();
  jpgBuf = static_cast<uint8_t*>(ps_malloc(kMaxJpgBytes));
  decodeJpgBuf = static_cast<uint8_t*>(ps_malloc(kMaxJpgBytes));
  canvas.setColorDepth(16);
  canvas.setPsram(true);
  canvasReady = canvas.createSprite(kPanelSize, kPanelSize) != nullptr;
  decodeCanvas.setColorDepth(16);
  decodeCanvas.setPsram(true);
  decodeCanvasReady = decodeCanvas.createSprite(kPanelSize, kPanelSize) != nullptr;
  if (canvasReady) {
    const size_t frameBytes = canvas.bufferLength();
    for (int i = 0; i < kMaxCacheSlots; ++i) {
      slotBuf[i] = static_cast<uint8_t*>(ps_malloc(frameBytes));
      if (!slotBuf[i]) break;
      maxReadySlots = i + 1;
    }
  }
  if (decodeCanvasReady && decodeJpgBuf) {
    // 把 JPEG 软解放到 Core 0（低优先级，不抢 Wi-Fi），Core 1 专心跑 50 FPS 动画和触控
    xTaskCreatePinnedToCore(decodeWorkerTask, "orbit-jpg-dec", 8192, nullptr, 1, &decodeTaskHandle, 0);
  }
  drawBootBanner(netCfg.valid() ? "CONNECTING WI-FI..." : "READY FOR USB / WI-FI");

  Serial.setRxBufferSize(32768);
  Serial.begin(115200);
  lastActivityMs = millis();
  if (netCfg.valid()) startWifiConnect();
}

void loop() {
  M5.update();
  pollAsyncDecodeResult();
  pollStream(Serial, "usb", usbLine, sizeof(usbLine), usbLen);
  pollWifiAndTcp();
  pollInputs();
  pollRingAnimation();
  pollPower();
  delay(hasActiveAnimation() ? 1 : 2);
}

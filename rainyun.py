import logging
import os
import random
import re
import time
import subprocess
import sys

import cv2
import ddddocr
import requests
from selenium import webdriver
from selenium.common import TimeoutException
from selenium.webdriver import ActionChains
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.chrome.webdriver import WebDriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.wait import WebDriverWait

try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass
# --- 修复1：正确的 webdriver_manager 导入 ---
try:
    from webdriver_manager.chrome import ChromeDriverManager
    try:
        from webdriver_manager.core.utils import ChromeType
    except ImportError:
        try:
            from webdriver_manager.chrome import ChromeType
        except ImportError:
            ChromeType = None
except ImportError:
    print("webdriver_manager未安装，将使用备用方式")
    ChromeDriverManager = None
    ChromeType = None

# --- 修复2：确保 notify 正常导入 ---
try:
    from notify import send
    print("已加载通知模块 (notify.py)")
except ImportError:
    print("警告: 未找到 notify.py，将无法发送通知。")
    def send(*args, **kwargs):
        pass


def _apply_stealth(driver):
    """干净模式：只清理 ChromeDriver 注入的 cdc_/$cdc_ 标记。

    参考 chizw/Rainyun-Qiandao 实测：Cap 的 PoW 会检测运行环境，注入
    stealth/指纹脚本或伪造 UA/navigator 属性会让 PoW 结果被服务端拒绝
    （点得到验证按钮、widget 短暂消失，但签到请求没发出、积分不变）。
    原生 UA 与内核一致才可通过，因此这里只删除 cdc_ 标记，不做任何伪造。
    """
    try:
        cleanup_js = r"""
        (function () {
          function clean() {
            try {
              Object.keys(window).forEach(function (k) {
                if (k.indexOf('cdc_') === 0 || k.indexOf('$cdc_') === 0) {
                  try { delete window[k]; } catch (e) {}
                }
              });
            } catch (e) {}
            try {
              Object.keys(document).forEach(function (k) {
                if (k.indexOf('cdc_') === 0 || k.indexOf('$cdc_') === 0) {
                  try { delete document[k]; } catch (e) {}
                }
              });
            } catch (e) {}
          }
          clean();
          setTimeout(clean, 0);
          setTimeout(clean, 100);
          setInterval(clean, 500);
          document.addEventListener('DOMContentLoaded', clean);
        })();
        """
        driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": cleanup_js})
    except Exception as e:
        print("cleanup script 注入失败: %s" % e)


def init_selenium(debug=False, headless=False):
    ops = webdriver.ChromeOptions()
    if headless:
        # 仅在显式要求时加 headless；CI 已改 xvfb-run 有头模式，因为
        # Cap 的 PoW 在 headless 下无法完成（chizw 实测结论）。
        for option in ['--headless=new', '--no-sandbox', '--disable-dev-shm-usage', '--disable-gpu']:
            ops.add_argument(option)
    ops.add_argument('--no-sandbox')
    ops.add_argument('--disable-dev-shm-usage')
    ops.add_argument('--disable-extensions')
    ops.add_argument('--disable-plugins')
    # 窗口必须小于 Xvfb 屏幕（1280x1024）：超出会被 Cap redeem 服务端 403
    ops.add_argument('--window-size=1260,900')
    ops.add_argument('--disable-blink-features=AutomationControlled')
    ops.add_argument('--no-proxy-server')
    # 中文环境与真实浏览器一致，避免语言指纹与 Cap 采集环境冲突
    ops.add_argument('--lang=zh-CN')
    ops.add_argument('--accept-lang=zh-CN,zh')
    # 禁后台节流：Cap instrumentation 脚本运行在隐藏 iframe，节流会
    # 导致脚本 20s 内不应答 -> Instrumentation timed out（必须常开）
    ops.add_argument('--disable-background-timer-throttling')
    ops.add_argument('--disable-backgrounding-occluded-windows')
    ops.add_argument('--disable-renderer-backgrounding')
    ops.add_argument('--disable-features=CalculateNativeWinOcclusion')
    # 采集浏览器 console 日志：Cap 的 PoW 失败以 error 事件暴露
    try:
        ops.set_capability("goog:loggingPrefs", {"browser": "ALL"})
    except Exception:
        pass
    
    is_github_actions = os.environ.get("GITHUB_ACTIONS", "false") == "true"
    if debug and not is_github_actions:
        ops.add_experimental_option("detach", True)
    
    try:
        if ChromeDriverManager:
            if ChromeType and hasattr(ChromeType, 'GOOGLE'):
                manager = ChromeDriverManager(chrome_type=ChromeType.GOOGLE)
            else:
                manager = ChromeDriverManager()
            driver_path = manager.install()
            service = Service(driver_path)
            driver = webdriver.Chrome(service=service, options=ops)
            return driver
    except Exception as e:
        print(f"webdriver-manager失败: {e}")

    # 备用方案
    try:
        driver = webdriver.Chrome(options=ops)
        return driver
    except Exception:
        pass
        
    raise Exception("无法初始化Selenium WebDriver")

def download_image(url, filename):
    os.makedirs("temp", exist_ok=True)
    try:
        response = requests.get(url, timeout=10, proxies={"http": None, "https": None}, verify=False)
        if response.status_code == 200:
            with open(os.path.join("temp", filename), "wb") as f:
                f.write(response.content)
            return True
        return False
    except Exception as e:
        logger.error(f"下载图片异常: {str(e)}")
        return False


def get_url_from_style(style):
    return re.search(r'url\(["\']?(.*?)["\']?\)', style).group(1)


def get_width_from_style(style):
    return re.search(r'width:\s*([\d.]+)px', style).group(1)


def get_height_from_style(style):
    return re.search(r'height:\s*([\d.]+)px', style).group(1)

# --- 修复3：process_captcha 需要使用全局变量 ---
def process_captcha(retry=0):
    # 声明使用全局变量，防止报错
    global ocr, det, wait, driver
    
    try:
        download_captcha_img()
        if check_captcha():
            logger.info("开始识别验证码")
            captcha = cv2.imread("temp/captcha.jpg")
            with open("temp/captcha.jpg", 'rb') as f:
                captcha_b = f.read()
            bboxes = det.detection(captcha_b)
            result = dict()
            for i in range(len(bboxes)):
                x1, y1, x2, y2 = bboxes[i]
                spec = captcha[y1:y2, x1:x2]
                cv2.imwrite(f"temp/spec_{i + 1}.jpg", spec)
                for j in range(3):
                    similarity, matched = compute_similarity(f"temp/sprite_{j + 1}.jpg", f"temp/spec_{i + 1}.jpg")
                    similarity_key = f"sprite_{j + 1}.similarity"
                    position_key = f"sprite_{j + 1}.position"
                    if similarity_key in result.keys():
                        if float(result[similarity_key]) < similarity:
                            result[similarity_key] = similarity
                            result[position_key] = f"{int((x1 + x2) / 2)},{int((y1 + y2) / 2)}"
                    else:
                        result[similarity_key] = similarity
                        result[position_key] = f"{int((x1 + x2) / 2)},{int((y1 + y2) / 2)}"
            if check_answer(result):
                for i in range(3):
                    similarity_key = f"sprite_{i + 1}.similarity"
                    position_key = f"sprite_{i + 1}.position"
                    positon = result[position_key]
                    logger.info(f"图案 {i + 1} 位于 ({positon})，匹配率：{result[similarity_key]}")
                    slideBg = wait.until(EC.visibility_of_element_located((By.XPATH, '//*[@id="slideBg"]')))
                    style = slideBg.get_attribute("style")
                    x, y = int(positon.split(",")[0]), int(positon.split(",")[1])
                    width_raw, height_raw = captcha.shape[1], captcha.shape[0]
                    width, height = float(get_width_from_style(style)), float(get_height_from_style(style))
                    x_offset, y_offset = float(-width / 2), float(-height / 2)
                    final_x, final_y = int(x_offset + x / width_raw * width), int(y_offset + y / height_raw * height)
                    ActionChains(driver).move_to_element_with_offset(slideBg, final_x, final_y).click().perform()
                confirm = wait.until(
                    EC.element_to_be_clickable((By.XPATH, '//*[@id="tcStatus"]/div[2]/div[2]/div/div')))
                logger.info("提交验证码")
                confirm.click()
                time.sleep(5)
                result = wait.until(EC.visibility_of_element_located((By.XPATH, '//*[@id="tcOperation"]')))
                if result.get_attribute("class") == 'tc-opera pointer show-success':
                    logger.info("验证码通过")
                    return
                else:
                    logger.error("验证码未通过，正在重试")
            else:
                logger.error("验证码识别失败，正在重试")
        else:
            logger.error("当前验证码识别率低，尝试刷新")
            
        # 确保在 iframe 内能找到 reload 元素，或者逻辑要切出去
        # 原逻辑未切换 frame，直接找 reload，这可能导致找不到元素报错
        # 简单修复：包裹在 try-except 中
        if retry < 2:
            try:
                 reload = driver.find_element(By.XPATH, '//*[@id="reload"]')
                 time.sleep(2)
                 reload.click()
                 time.sleep(5)
                 process_captcha(retry + 1)
            except:
                 pass

    except TimeoutException:
        logger.error("获取验证码图片失败")
    except Exception as e:
        logger.error(f"处理验证码时发生错误: {e}") # 打印具体错误，方便调试


def download_captcha_img():
    # 声明使用全局 wait
    global wait
    
    if os.path.exists("temp"):
        for filename in os.listdir("temp"):
            file_path = os.path.join("temp", filename)
            if os.path.isfile(file_path) or os.path.islink(file_path):
                os.remove(file_path)
    slideBg = wait.until(EC.visibility_of_element_located((By.XPATH, '//*[@id="slideBg"]')))
    img1_style = slideBg.get_attribute("style")
    img1_url = get_url_from_style(img1_style)
    logger.info("开始下载验证码图片(1): " + img1_url)
    download_image(img1_url, "captcha.jpg")
    sprite = wait.until(EC.visibility_of_element_located((By.XPATH, '//*[@id="instruction"]/div/img')))
    img2_url = sprite.get_attribute("src")
    logger.info("开始下载验证码图片(2): " + img2_url)
    download_image(img2_url, "sprite.jpg")


def check_captcha() -> bool:
    # 声明使用全局 ocr
    global ocr
    
    try:
        raw = cv2.imread("temp/sprite.jpg")
        if raw is None: return False
        
        gray = cv2.cvtColor(raw, cv2.COLOR_BGR2GRAY)
        laplacian = cv2.Laplacian(gray, cv2.CV_64F).var()
        if laplacian < 50: return False
            
        h, w = raw.shape[:2]
        for i in range(3):
            w_segment = w // 3
            start_x = max(0, w_segment * i + 2)
            end_x = min(w, w_segment * (i + 1) - 2)
            temp = raw[:, start_x:end_x]
            cv2.imwrite(f"temp/sprite_{i + 1}.jpg", temp)
            
            with open(f"temp/sprite_{i + 1}.jpg", mode="rb") as f:
                temp_rb = f.read()
            try:
                result = ocr.classification(temp_rb)
                if result in ["0", "1"]: return False
            except Exception:
                return False
        return True
    except Exception:
        return False


def check_answer(d: dict) -> bool:
    flipped = dict()
    for key in d.keys():
        flipped[d[key]] = key
    if len(d.values()) != len(flipped.keys()):
        return False
    return True


def preprocess_image(image):
    blurred = cv2.GaussianBlur(image, (5, 5), 0)
    thresh = cv2.adaptiveThreshold(blurred, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 11, 2)
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))
    morph = cv2.morphologyEx(thresh, cv2.MORPH_CLOSE, kernel)
    return morph

def compute_similarity(img1_path, img2_path):
    img1 = cv2.imread(img1_path, cv2.IMREAD_GRAYSCALE)
    img2 = cv2.imread(img2_path, cv2.IMREAD_GRAYSCALE)
    if img1 is None or img2 is None: return 0.0, 0
    
    scale = 100.0 / max(img1.shape) if max(img1.shape) > 100 else 1.0
    img1 = cv2.resize(img1, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    scale = 100.0 / max(img2.shape) if max(img2.shape) > 100 else 1.0
    img2 = cv2.resize(img2, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    
    img1 = preprocess_image(img1)
    img2 = preprocess_image(img2)

    try:
        sift = cv2.SIFT_create()
        kp1, des1 = sift.detectAndCompute(img1, None)
        kp2, des2 = sift.detectAndCompute(img2, None)
        if des1 is None or des2 is None: return 0.0, 0

        flann = cv2.FlannBasedMatcher(dict(algorithm=1, trees=5), dict(checks=50))
        matches = flann.knnMatch(des1, des2, k=2)
        good = [m for m, n in matches if m.distance < 0.7 * n.distance]
        
        if len(good) == 0: return 0.0, 0
        feature_factor = min(1.0, len(kp1) / 100.0, len(kp2) / 100.0)
        match_ratio = len(good) / min(len(des1), len(des2))
        return match_ratio * 0.7 + feature_factor * 0.3, len(good)
    except Exception:
        return 0.0, 0


def select_daily_reward(driver, wait):
    """新版每日签到弹窗：在"选择今日奖励"中点选 500 积分（每天可任选一种奖励）

    关键：Vuetify 关闭弹窗后 DOM 节点仍留在页面里，必须用可见性判断，
    不能只用 textContent，否则会误判"弹窗仍在"而重复点击（选中又被取消）。
    """
    # 判定"可见的"奖励弹窗容器（有实际尺寸且在视口内）。
    # 注意：Vuetify 弹窗常用 position:fixed 挂在 body 下，offsetParent 恒为 null，
    # 不能再用 offsetParent 判断，改用 rect 在视口内 + visibility/display。
    FIND_POPUP_JS = r"""
        (function() {
            var ms = Array.from(document.querySelectorAll('.modal.fade.show, .modal[style*="display: block"]'));
            for (var i = 0; i < ms.length; i++) {
                var m = ms[i];
                if ((m.textContent || '').indexOf('选择今日奖励') < 0) continue;
                var r = m.getBoundingClientRect();
                var st = getComputedStyle(m);
                if (r.width > 200 && r.height > 200
                    && st.visibility !== 'hidden' && st.display !== 'none') return m;
            }
            return null;
        })()
    """

    def popup_open(d):
        try:
            return d.execute_script("return (" + FIND_POPUP_JS + ") !== null;")
        except Exception:
            return False

    try:
        WebDriverWait(driver, 12, poll_frequency=0.3).until(lambda d: popup_open(d))
    except TimeoutException:
        logger.info("未出现奖励选择弹窗，跳过选择步骤")
        # 弹窗没出现说明签到入口点击没生效，把页面可见按钮打出来辅助诊断
        try:
            btns = driver.execute_script(r"""
                var out = [];
                var all = Array.from(document.querySelectorAll('button,a,[role=button],span'));
                for (var i = 0; i < all.length; i++) {
                    var e = all[i];
                    if (!e.offsetParent) continue;
                    var t = (e.textContent || '').replace(/\\s+/g, ' ').trim();
                    if (t && t.length < 20 && (t.indexOf('签到') >= 0 || t.indexOf('领取') >= 0)) {
                        out.push(t + '|' + e.tagName + '|' + (typeof e.className === 'string' ? e.className.slice(0, 60) : ''));
                    }
                }
                return out.slice(0, 15);
            """)
            logger.info("页面可见签到类按钮: %s", btns)
        except Exception:
            pass
        return
    logger.info("检测到'选择今日奖励'弹窗（可见），准备选择 500 积分")

    # 把弹窗真实 DOM 打进日志，便于下次诊断
    try:
        dom = driver.execute_script("var e=(" + FIND_POPUP_JS + ");return e?e.outerHTML.slice(0,5000):'NULL';")
        logger.info("奖励弹窗DOM: %s", dom)
    except Exception:
        pass

    # 用 JS 找"500 积分"文字，向上定位真正可点击的卡片祖先并打标记
    marked = driver.execute_script(r"""
        var all = Array.from(document.querySelectorAll('*'));
        var leaf = null;
        for (var i = 0; i < all.length; i++) {
            var el = all[i];
            if (el.children.length !== 0) continue;
            var t = (el.textContent || '').replace(/\s+/g, ' ').trim();
            if (t.indexOf('500') >= 0 && t.indexOf('积分') >= 0 && t.indexOf('抽奖') < 0) {
                leaf = el; break;
            }
        }
        if (!leaf) return false;
        var p = leaf, target = leaf;
        for (var j = 0; j < 8 && p && p !== document.body; j++) {
            var r = p.getBoundingClientRect();
            var cls = (typeof p.className === 'string') ? p.className : '';
            var role = p.getAttribute('role') || '';
            var tab = p.getAttribute('tabindex');
            if (r.width > 80 && r.height > 40 &&
                (role === 'button' || tab !== null || /card|option|reward|select|choice|item/i.test(cls))) {
                target = p; break;
            }
            p = p.parentElement;
        }
        target.setAttribute('data-ry-pick', '1');
        return true;
    """)
    if not marked:
        logger.error("未能定位 500 积分卡片，签到可能未完成")
        return

    from selenium.webdriver.common.action_chains import ActionChains
    try:
        target = WebDriverWait(driver, 5).until(
            lambda d: d.find_element(By.CSS_SELECTOR, "[data-ry-pick='1']"))
        driver.execute_script("arguments[0].scrollIntoView({block:'center'});", target)
        time.sleep(0.6)
        rect = driver.execute_script(
            "var e=document.querySelector(\"[data-ry-pick='1']\");var r=e.getBoundingClientRect();"
            "return [Math.round(r.x),Math.round(r.y),Math.round(r.width),Math.round(r.height)];")
        logger.info("500积分卡片矩形: %s", rect)
        # headless 下 ActionChains 真实点击偶发不命中（与签到入口同一问题），
        # JS click 实测可靠触发签到请求，优先用 JS click。
        driver.execute_script("arguments[0].click();", target)
        logger.info("已 JS 点击 500 积分卡片")
        time.sleep(1.5)
        # 兜底：若点击后既没出现 cap 验证、卡片仍在，再真实点击一次
        try:
            still_pick = driver.execute_script(
                "return !!document.querySelector('[data-ry-pick=\'1\']');")
            if still_pick and not driver.find_elements(By.CSS_SELECTOR, "cap-widget"):
                ActionChains(driver).move_to_element(target).pause(0.3).click().perform()
                logger.info("已 ActionChains 兜底点击 500 积分卡片")
                time.sleep(1.0)
        except Exception:
            pass
    except Exception as e:
        logger.warning("点击 500 积分卡片失败: %s", e)

    # 实测：点 500 卡片后直接进入站内人机验证（cap-widget），无需二次确认。
    # 旧版"确认按钮"逻辑 words 含"领取"，会误点到背景的"领取消费积分"链接，已删除。
    #
    # 关键时序：cap-widget 验证通过后签到请求才会发出、弹窗才会关闭。
    # 旧版在外层才做验证，这里先傻等 8 秒弹窗关闭（验证没做永远等不到），浪费且状态混乱。
    # 现在当场做验证，再做后续等待；外层 handle_click_verify_popup 作为二次兜底。
    try:
        handle_click_verify_popup(driver, wait)
    except Exception as e:
        logger.warning(f"奖励弹窗内人机验证处理出错（继续执行）: {e}")

    # 用可见性等待弹窗关闭（不再用 textContent 误判）
    try:
        WebDriverWait(driver, 8, poll_frequency=0.3).until(lambda d: not popup_open(d))
        logger.info("弹窗已关闭，500 积分选择完成")
    except TimeoutException:
        logger.warning("弹窗仍可见，签到可能未完成（DOM 已在上方日志打印）")


def handle_click_verify_popup(driver, wait):
    """处理雨云新版站内人机验证弹窗。

    实测 DOM（2026-12，jackview 账号现场抓取）：
      <div class="modal show"><div class="modal-dialog cap-captcha-dialog">
        <div class="modal-content">
          <h5 class="modal-title">人机验证</h5>
          <cap-widget data-cap-api-endpoint="https://cap.rainyun.cn/d70bd4ba88/"
                      data-cap-lang="zh-cn" data-cap-i18n-initial-state="点击验证">
            # shadowRoot（关键：普通 querySelectorAll 搜不到这里）：
            <div class="captcha" role="group" aria-label="Cap 验证">
              <div class="captcha-trigger" part="trigger" role="button" tabindex="0"
                   aria-label="点击以确认你是真人" aria-live="polite">
                <div class="checkbox" part="checkbox">...</div>
                <p part="label" class="label-wrapper"><span class="label active">点击验证</span></p>
              </div>
            </div>
          </cap-widget>
        </div>
      </div></div>

    根因：验证按钮在 Web Component 的 Shadow DOM 里，document 层搜"点击验证"
    永远为空，所以旧版一直报"未出现人机弹窗"。必须用 Selenium 的 shadow_root
    或 JS 穿透 shadowRoot 拿到元素/坐标。

    另一个关键点：cap 有 interaction checks（isTrusted 校验），JS dispatchEvent
    的事件 isTrusted=false 会被拦（实测报 [invalid_solution] Blocked by
    interaction checks）。必须用 ActionChains 发真实指针事件。
    """
    def find_widget(d):
        # Web Component 的 is_displayed() 对 shadow DOM 元素判定不可靠，
        # 用 JS 读 getBoundingClientRect + computedStyle 判断真实可见。
        try:
            for w in d.find_elements(By.CSS_SELECTOR, "cap-widget"):
                try:
                    vis = d.execute_script(r"""
                        var w = arguments[0];
                        if (!w) return false;
                        var r = w.getBoundingClientRect();
                        var st = window.getComputedStyle(w);
                        return r.width > 50 && r.height > 20
                            && st.display !== 'none' && st.visibility !== 'hidden'
                            && r.bottom > 0 && r.top < window.innerHeight;
                    """, w)
                    if vis:
                        return w
                except Exception:
                    continue
        except Exception:
            pass
        return None

    # 点完 500 积分后 cap-widget 异步加载，轮询等它出现（最多 10 秒）
    widget = None
    for _ in range(40):
        widget = find_widget(driver)
        if widget is not None:
            break
        time.sleep(0.25)

    if widget is None:
        # 兜底：再看是否有标题“人机验证”的可见弹窗（防止 DOM 结构再变）
        try:
            titles = driver.execute_script(r"""
                var out = [];
                var ts = Array.from(document.querySelectorAll('.modal-title,h5'));
                for (var i = 0; i < ts.length; i++) {
                    var e = ts[i];
                    var t = (e.textContent || '').replace(/\\s+/g, '');
                    var r = e.getBoundingClientRect();
                    if (t.indexOf('人机验证') >= 0 && r.width > 0 && r.height > 0) out.push(e);
                }
                return out.length;
            """)
            if not titles:
                logger.info("未出现'点击验证'人机弹窗（无 cap-widget / 人机验证标题），跳过")
                return
        except Exception:
            logger.info("未出现'点击验证'人机弹窗，跳过")
            return

    logger.info("检测到人机验证弹窗（cap-widget），准备点击验证")
    try:
        logger.info("cap-widget DOM: %s", (widget.get_attribute("outerHTML") or "")[:800])
    except Exception:
        pass

    from selenium.webdriver.common.action_chains import ActionChains

    clicked = False
    # 方式1：Selenium 4 原生 shadow_root 定位 trigger，真实鼠标点击（isTrusted=true）
    try:
        driver.execute_script("arguments[0].scrollIntoView({block:'center'});", widget)
        time.sleep(0.3)
        sr = widget.shadow_root
        trigger = sr.find_element(By.CSS_SELECTOR, ".captcha-trigger")
        if trigger is not None:
            ActionChains(driver).move_to_element(trigger).pause(0.4).click().perform()
            clicked = True
            logger.info("已通过 shadow_root 真实点击'点击验证'trigger")
    except Exception as e:
        logger.warning("shadow_root 点击失败: %s", e)

    # 方式2：JS 穿透 shadowRoot 拿到坐标，按坐标真实鼠标点击
    if not clicked:
        try:
            driver.execute_script("arguments[0].scrollIntoView({block:'center'});", widget)
            time.sleep(0.3)
            box = driver.execute_script(r"""
                var w = document.querySelector('cap-widget');
                if (!w) return null;
                var t = (w.shadowRoot && w.shadowRoot.querySelector('.captcha-trigger')) || w;
                var r = t.getBoundingClientRect();
                return [Math.round(r.x + r.width / 2), Math.round(r.y + r.height / 2)];
            """)
            if box:
                cx, cy = int(box[0]), int(box[1])
                # move_by_offset 是相对当前指针，先用 body 归零再移动到绝对坐标
                ActionChains(driver).move_to_element(driver.find_element(By.TAG_NAME, "body")).perform()
                ActionChains(driver).move_by_offset(cx, cy).pause(0.4).click().perform()
                clicked = True
                logger.info("已按 shadowRoot 坐标真实点击'点击验证'(%d,%d)", cx, cy)
        except Exception as e:
            logger.warning("shadowRoot 坐标点击失败: %s", e)

    if not clicked:
        logger.warning("未能点击验证框，签到可能被拦截")
        return

    # 等待验证通过：data-state=done / cap-token 有值 / widget 消失或不可见
    # 最多约 120s：Cap PoW 在 CI 上实测 13~35s，80 轮(20s)不够
    for _ in range(480):
        try:
            ws = driver.find_elements(By.CSS_SELECTOR, "cap-widget")
            if not ws:
                logger.info("cap-widget 已消失，验证通过")
                time.sleep(1)
                return
            w = ws[0]
            st = (w.get_attribute("data-state") or "").lower()
            if st == "done":
                logger.info("cap-widget data-state=done，验证通过")
                time.sleep(1)
                return
            token = driver.execute_script(r"""
                var w = document.querySelector('cap-widget');
                if (!w) return '';
                var inp = (w.shadowRoot && w.shadowRoot.querySelector('input'))
                          || w.querySelector('input[name=cap-token]');
                return inp ? (inp.value || '') : '';
            """)
            if token:
                logger.info("cap-token 已生成，验证通过")
                time.sleep(1)
                return
            if not w.is_displayed():
                logger.info("cap-widget 已隐藏，验证通过")
                return
        except Exception:
            break
        time.sleep(0.25)
    logger.warning("等待验证通过超时，签到可能未完成（检查网络/代理或验证码是否被拦截）")


def sign_in_account(user, pwd, debug=False, headless=False):
    timeout = 15
    driver = None
    
    # --- 修复4：声明全局变量，以便 process_captcha 调用 ---
    global ocr, det, wait 
    
    try:
        logger.info(f"开始处理账户: {user}")
        if not debug:
            time.sleep(random.randint(5, 10))
        
        logger.info("初始化 ddddocr")
        ocr = ddddocr.DdddOcr(ocr=True, show_ad=False)
        det = ddddocr.DdddOcr(det=True, show_ad=False)
        
        logger.info("初始化 Selenium")
        driver = init_selenium(debug=debug, headless=headless)
        
        # 临时将 driver 设为全局，供 process_captcha 使用
        globals()['driver'] = driver 
        
        # chizw 实测：完整 stealth.min.js / 指纹伪造会让 Cap PoW 被拒。
        # 只清 ChromeDriver 的 cdc_ 标记，保持原生 UA 与内核一致。
        _apply_stealth(driver)
        
        logger.info("发起登录请求")
        driver.get("https://app.rainyun.com/auth/login")
        wait = WebDriverWait(driver, timeout)
        
        # 登录流程
        username = wait.until(EC.visibility_of_element_located((By.NAME, 'login-field')))
        password = wait.until(EC.visibility_of_element_located((By.NAME, 'login-password')))
        try:
            login_button = wait.until(EC.element_to_be_clickable((By.XPATH, '//*[@id="app"]/div[1]/div[1]/div/div[2]/fade/div/div/span/form/button')))
        except:
            login_button = wait.until(EC.element_to_be_clickable((By.CSS_SELECTOR, 'button[type="submit"]')))
            
        username.clear()
        password.clear()
        username.send_keys(user)
        time.sleep(0.5)
        password.send_keys(pwd)
        time.sleep(0.5)
        driver.execute_script("arguments[0].click();", login_button)
        
        # 登录验证码
        try:
            wait.until(EC.visibility_of_element_located((By.ID, 'tcaptcha_iframe_dy')))
            logger.warning("触发验证码！")
            driver.switch_to.frame("tcaptcha_iframe_dy")
            process_captcha()
        except TimeoutException:
            logger.info("未触发验证码")
        
        time.sleep(5)
        driver.switch_to.default_content()
        
        if "dashboard" in driver.current_url:
            logger.info("登录成功！")
            logger.info("正在转到赚取积分页")
            
            # --- 修复5：给点击操作增加稳定性 ---
            for _ in range(3):
                try:
                    driver.get("https://app.rainyun.com/account/reward/earn")
                    wait.until(EC.presence_of_element_located((By.TAG_NAME, 'body')))
                    time.sleep(3)

                    try:
                        # 限定在“每日签到”这一行查找对应的按钮/状态，避免其它行干扰
                        claim_btns = driver.find_elements(By.XPATH, "//span[contains(text(),'每日签到')]/following::a[contains(@href,'/account/reward/earn')][1]")
                        if any(el.is_displayed() for el in claim_btns):
                            logger.info("检测到‘每日签到’行的‘领取奖励’，进入签到流程")
                        else:
                            completed = driver.find_elements(By.XPATH, "//span[contains(text(),'每日签到')]/following::span[contains(text(),'已完成')][1]")
                            if any(el.is_displayed() for el in completed):
                                logger.info("‘每日签到’显示已完成，跳过当前账号")
                                try:
                                    points_raw = driver.find_element(By.XPATH, '//*[@id="app"]/div[1]/div[3]/div[2]/div/div/div[2]/div[1]/div[1]/div/p/div/h3').get_attribute("textContent")
                                    current_points = int(''.join(re.findall(r'\d+', points_raw)))
                                except:
                                    current_points = 0
                                return True, user, current_points, None
                    except Exception:
                        pass

                    # --- 新版签到入口：优先用 JS 按文字"去签到"定位可点击祖先 ---
                    # 只有点“去签到”/“领取奖励”才会弹出奖励选择弹窗；点“赚取积分”导航不会
                    earn = driver.execute_script(r"""
                        var all = Array.from(document.querySelectorAll('*'));
                        function findBtn(words) {
                            for (var i = 0; i < all.length; i++) {
                                var el = all[i];
                                if (el.children.length !== 0) { continue; }
                                var t = (el.textContent || '').trim();
                                var hit = false;
                                for (var k = 0; k < words.length; k++) {
                                    if (t.indexOf(words[k]) >= 0) { hit = true; break; }
                                }
                                if (!hit) { continue; }
                                // 实测：真实点击热区在"去签到"叶子 span(.badge) 上；
                                // 点整个 button 的中心落在右侧空白区，不会弹出奖励弹窗。
                                // 因此直接返回叶子节点，让 ActionChains 点它的中心。
                                return el;
                            }
                            return null;
                        }
                        return findBtn(['去签到', '领取奖励']);
                    """)
                    if earn is None:
                        # 兜底：按“每日签到”行同级的 earn 链接
                        try:
                            cands = driver.find_elements(By.XPATH,
                                "//span[contains(text(),'每日签到')]/following::a[contains(@href,'/account/reward/earn')][1]")
                            earn = next((c for c in cands if c.is_displayed()), None)
                        except Exception:
                            earn = None
                    
                    if earn:
                        driver.execute_script("arguments[0].scrollIntoView({block:'center'});", earn)
                        time.sleep(1)
                        try:
                            logger.info("签到入口DOM: %s",
                                (earn.get_attribute("outerHTML") or "")[:600])
                        except Exception:
                            pass
                        logger.info("点击签到入口（去签到/领取奖励），使用真实鼠标点击")
                        # 真实鼠标点击：JS click() 不触发 Vue 弹窗时改用 ActionChains
                        from selenium.webdriver.common.action_chains import ActionChains

                        # 弹窗是否已出现（复用 select_daily_reward 的可见性判定思路，
                        # 但这里用轻量版：查可见的 daily-check-in modal）
                        def reward_modal_visible(d):
                            """严格判定奖励弹窗真正可见（.modal.fade.show + 标题 + 尺寸）。

                            旧版用 reward 卡片尺寸判断，headless 下误报（日志 8ms 就报"已出现"），
                            使 ActionChains 被误判成功、JS click 兜底没机会执行。
                            """
                            try:
                                return bool(d.execute_script(r"""
                                    var ms = document.querySelectorAll('.modal.fade.show, .modal[style*="display: block"]');
                                    for (var i = 0; i < ms.length; i++) {
                                        var m = ms[i];
                                        if ((m.textContent || '').indexOf('选择今日奖励') < 0) continue;
                                        var r = m.getBoundingClientRect();
                                        var st = getComputedStyle(m);
                                        if (r.width > 200 && r.height > 200
                                            && st.display !== 'none' && st.visibility !== 'hidden') return true;
                                    }
                                    return false;
                                """))
                            except Exception:
                                return False

                        clicked = False
                        # 重试链：真实点击 → 确认弹窗 → JS click → 真实点击。
                        # headless 下 ActionChains 偶发不命中热区（2026-12-14 日志），
                        # 而 JS click 实测能触发 BootstrapVue 弹窗，两者互补。
                        for attempt, do_js in enumerate([True, False, True], 1):
                            try:
                                if do_js:
                                    driver.execute_script("arguments[0].click();", earn)
                                    logger.info("第 %d 次尝试：JS click", attempt)
                                else:
                                    ActionChains(driver).move_to_element(earn).pause(0.4).click().perform()
                                    logger.info("第 %d 次尝试：ActionChains 真实点击", attempt)
                                clicked = True
                            except Exception as ac_err:
                                logger.warning("第 %d 次点击失败: %s", attempt, ac_err)
                                continue
                            # 点完等弹窗：先留 0.6s 让 Vue 动画稳定，再轮询避免过渡态误判
                            time.sleep(0.6)
                            try:
                                WebDriverWait(driver, 4, poll_frequency=0.3).until(
                                    lambda d: reward_modal_visible(d))
                                logger.info("点击后奖励弹窗已出现")
                                break
                            except TimeoutException:
                                logger.info("第 %d 次点击后弹窗未出现", attempt)
                        else:
                            logger.warning("三次点击均未弹出奖励弹窗，继续后续流程兜底")

                        # --- 新版改动：点击赚取积分后会弹出“选择今日奖励”弹窗 ---
                        # 每天可任选一种奖励（500 积分 / 抽奖券×1），这里固定选 500 积分
                        try:
                            select_daily_reward(driver, wait)
                        except Exception as e:
                            logger.warning(f"奖励选择流程出错（继续执行）: {e}")

                        # 兜底：真实点击后弹窗仍没出现，重试一轮（JS 点击 → 真实点击）
                        try:
                            from selenium.webdriver.common.action_chains import ActionChains as _AC
                            if _AC and not clicked:
                                pass
                        except Exception:
                            pass

                        # --- 新版改动：选完奖励后可能弹出站内“人机验证/点击验证”弹窗 ---
                        # 形态：同页弹窗（非腾讯 tcaptcha iframe），里面是一个 checkbox
                        #「点击验证」，点击后勾选、弹窗自动关闭、签到请求放行。
                        try:
                            handle_click_verify_popup(driver, wait)
                        except Exception as e:
                            logger.warning(f"点击验证弹窗处理出错（继续执行）: {e}")

                        # --- 验证码：循环处理（腾讯验证常在通过后二次弹出） ---
                        logger.info("等待验证码加载（如果有）...")
                        for cap_round in range(1, 4):
                            try:
                                WebDriverWait(driver, 12, poll_frequency=0.3).until(
                                    EC.visibility_of_element_located((By.ID, "tcaptcha_iframe_dy"))
                                )
                            except TimeoutException:
                                logger.info("未再弹出验证码，验证码环节结束" if cap_round > 1 else "未触发验证码，继续")
                                driver.switch_to.default_content()
                                break
                            logger.info(f"第 {cap_round} 轮人机验证，处理中...")
                            try:
                                wait.until(EC.frame_to_be_available_and_switch_to_it((By.ID, "tcaptcha_iframe_dy")))
                                process_captcha()
                            except Exception as e:
                                logger.error(f"第 {cap_round} 轮验证码处理出错: {e}")
                            finally:
                                driver.switch_to.default_content()
                            time.sleep(3)
                        else:
                            logger.warning("验证码处理已达 3 轮上限，签到可能未完成")
                        
                        logger.info("赚取积分操作完成")
                        # 给异步签到请求留时间，再读积分
                        time.sleep(3)
                        break
                    else:
                        driver.refresh()
                        time.sleep(3)
                except Exception as e:
                    logger.error(f"出错: {e}")
                    time.sleep(3)
            
            driver.implicitly_wait(5)
            # 简单的积分获取（不对比，保持原逻辑）
            try:
                points_el = driver.find_element(By.XPATH, '//*[@id="app"]/div[1]/div[3]/div[2]/div/div/div[2]/div[1]/div[1]/div/p/div/h3')
                points_raw = points_el.get_attribute("textContent")
                current_points = int(''.join(re.findall(r'\d+', points_raw or '')))
                logger.info(f"当前剩余积分: {current_points} | 约为 {current_points / 2000:.2f} 元")
            except Exception as _pe:
                logger.warning(f"读取积分失败: {_pe}")
                current_points = 0
                
            logger.info("任务执行成功！")
            return True, user, current_points, None
        else:
            return False, user, 0, "登录失败"

    except Exception as e:
        logger.error(f"异常: {str(e)}", exc_info=True)
        return False, user, 0, str(e)
    finally:
        if driver:
            try: driver.quit()
            except: pass

if __name__ == "__main__":
    is_github_actions = os.environ.get("GITHUB_ACTIONS", "false") == "true"
    debug = os.environ.get('DEBUG', 'false').lower() == 'true'
    headless = os.environ.get('HEADLESS', 'false').lower() == 'true'
    # xvfb-run 提供虚拟显示，CI 上用有头模式完成 Cap PoW
    if is_github_actions and os.environ.get("DISPLAY"):
        headless = False
    
    logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
    logger = logging.getLogger(__name__)
    
    ocr = None
    det = None
    wait = None

    ver = "2.2 (Fix)"
    logger.info("------------------------------------------------------------------")
    logger.info(f"雨云自动签到工作流 v{ver}")
    logger.info("------------------------------------------------------------------")
    
    accounts = []
    users_env = os.environ.get("RAINYUN_USER", "")
    passwords_env = os.environ.get("RAINYUN_PASS", "")
    users = [user.strip() for user in users_env.split('\n') if user.strip()]
    passwords = [pwd.strip() for pwd in passwords_env.split('\n') if pwd.strip()]
    
    if len(users) == len(passwords) and len(users) > 0:
        for user, pwd in zip(users, passwords):
            accounts.append((user, pwd))
    else:
        logger.error("未找到有效账户配置或数量不匹配")
        exit(1)
    
    results = []
    for i, (user, pwd) in enumerate(accounts, 1):
        logger.info(f"\n=== 开始处理第 {i} 个账户: {user} ===")
        result = sign_in_account(user, pwd, debug=debug, headless=headless)
        results.append(result)
        logger.info(f"=== 第 {i} 个账户处理完成 ===\n")
    
    # 生成统一通知
    success_count = sum(1 for r in results if r[0])
    total_count = len(results)
    
    if success_count == total_count:
        notification_title = f"✅ 雨云自动签到完成 - 全部成功"
    elif success_count > 0:
        notification_title = f"⚠️ 雨云自动签到完成 - 部分成功 ({success_count}/{total_count})"
    else:
        notification_title = f"❌ 雨云自动签到完成 - 全部失败"
    
    notification_content = f"雨云自动签到结果汇总：\n\n总账户数: {total_count}\n成功账户数: {success_count}\n失败账户数: {total_count - success_count}\n\n详细结果：\n"
    
    for i, (success, user, points, error_msg) in enumerate(results, 1):
        if success:
            notification_content += f"{i}. ✅ {user}\n   积分: {points} | 约 {points / 2000:.2f} 元\n"
        else:
            notification_content += f"{i}. ❌ {user}\n   错误: {error_msg}\n"
    
    # 发送统一通知
    try:
        send(notification_title, notification_content)
        logger.info("统一通知发送成功")
    except Exception as e:
        logger.error(f"发送通知失败: {e}")

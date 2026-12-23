import streamlit as st
import tinytuya
import json
import threading
import time

# ==========================================
# 1. ตั้งค่าหน้าเว็บ
# ==========================================
st.set_page_config(page_title="Universal Tuya Dashboard", page_icon="⚡", layout="wide")

st.markdown("""
<style>
    .stApp [data-testid="stStatusWidget"] { display: none; }
    div[data-testid="stVerticalBlock"] > div {
        background-color: #f8f9fa;
        border-radius: 12px;
        padding: 14px;
        box-shadow: 0 1px 3px rgba(0,0,0,0.06);
    }
</style>
""", unsafe_allow_html=True)

# ==========================================
# 2. ข้อมูล API สำหรับ Tuya Cloud
# ==========================================
API_KEY = "e4vndgyns3g7cepmvs38"
API_SECRET = "d0ce0c65e2834cd88ad99f84e40fea8f"
API_REGION = "us"
API_DEVICE_ID = "eb37c269942442d1d3nqvw"

@st.cache_resource
def get_cloud_client():
    return tinytuya.Cloud(
        apiRegion=API_REGION,
        apiKey=API_KEY,
        apiSecret=API_SECRET,
        apiDeviceID=API_DEVICE_ID
    )

cloud_client = get_cloud_client()

def sync_devices_from_cloud():
    try:
        raw_res = cloud_client.getdevices(True)
        dev_list = []
        if isinstance(raw_res, dict) and 'result' in raw_res:
            dev_list = raw_res['result']
        elif isinstance(raw_res, list):
            dev_list = raw_res
            
        if dev_list:
            formatted_devices = []
            for d in dev_list:
                item = d.copy()
                if 'local_key' in item and 'key' not in item:
                    item['key'] = item['local_key']
                if 'status' in item and isinstance(item['status'], list):
                    item['mapping'] = {str(s.get('code')): s.get('value') for s in item['status']}
                formatted_devices.append(item)

            with open('devices.json', 'w', encoding='utf-8') as f:
                json.dump(formatted_devices, f, indent=4, ensure_ascii=False)
            st.cache_data.clear()
            return True, len(formatted_devices)
        return False, f"Cloud ตอบกลับว่า: {raw_res}"
    except Exception as e:
        return False, f"เกิดข้อผิดพลาด: {str(e)}"

# ==========================================
# 3. โหลดรายการอุปกรณ์ & ตรวจสอบ Local IP
# ==========================================
@st.cache_data
def load_devices():
    try:
        with open('devices.json', 'r', encoding='utf-8') as f:
            devices = json.load(f)
            return [d for d in devices if 'id' in d and 'key' in d]
    except Exception:
        return []

all_devices = load_devices()

@st.cache_resource
def get_ip_cache():
    return {}

ip_cache = get_ip_cache()

def resolve_device_ip(dev_id):
    if dev_id in ip_cache and ip_cache[dev_id]:
        return ip_cache[dev_id]
    try:
        scanned = tinytuya.deviceScan(False, 0.8)
        for ip, info in scanned.items():
            scanned_id = info.get('gwId') or info.get('id')
            if scanned_id:
                ip_cache[scanned_id] = ip
        if dev_id in ip_cache:
            return ip_cache[dev_id]
    except Exception:
        pass
    return None

# ==========================================
# 4. เมนู Sidebar
# ==========================================
st.sidebar.title("📱 อุปกรณ์ทั้งหมด")

if st.sidebar.button("🔄 ซิงค์อุปกรณ์ใหม่จากคลาวด์", use_container_width=True):
    with st.spinner("กำลังเชื่อมต่อ Tuya Cloud..."):
        ok, msg = sync_devices_from_cloud()
        if ok:
            st.sidebar.success(f"ซิงค์สำเร็จ! พบ {msg} อุปกรณ์")
            time.sleep(1)
            st.rerun()
        else:
            st.sidebar.error(f"ซิงค์ล้มเหลว: {msg}")

if not all_devices:
    st.warning("⚠️ ยังไม่มีรายการอุปกรณ์ กรุณากดปุ่ม '🔄 ซิงค์อุปกรณ์ใหม่จากคลาวด์' ด้านซ้าย")
    st.stop()

device_options = {
    f"{d.get('name', 'Unnamed')} ({d.get('product_name', d.get('category', 'Device'))})": d
    for d in all_devices
}

selected_display_name = st.sidebar.selectbox("เลือกอุปกรณ์ที่ต้องการควบคุม:", list(device_options.keys()))
current_dev_info = device_options[selected_display_name]

DEV_ID = current_dev_info.get('id')
DEV_KEY = current_dev_info.get('key')
DEV_NAME = current_dev_info.get('name', 'Tuya Device')
DEV_CATEGORY = current_dev_info.get('category', '')
DEV_PRODUCT = current_dev_info.get('product_name', '')

st.sidebar.divider()
st.sidebar.markdown(f"**ID:** `{DEV_ID}`")
st.sidebar.markdown(f"**Category:** `{DEV_CATEGORY}`")

# ==========================================
# 5. Robust Hybrid Device Manager
# ==========================================
@st.cache_resource
def get_hybrid_manager(dev_id, dev_key, dev_cat):
    class HybridManager:
        def __init__(self, dev_id, dev_key, dev_cat):
            self.states = {}
            self.lock = threading.Lock()
            self.dev_id = dev_id
            self.dev_key = dev_key
            self.dev_cat = dev_cat
            self.dev = None
            self.mode = "Checking"
            self.lock_until = 0  # Timestamp ป้องกันการ Overwrite ชั่วคราวขณะเพิ่งสั่งงาน
            
            self.running = True
            threading.Thread(target=self._worker_loop, daemon=True).start()

        def _init_local(self):
            ip = resolve_device_ip(self.dev_id)
            if ip:
                try:
                    self.dev = tinytuya.OutletDevice(self.dev_id, ip, self.dev_key)
                    self.dev.set_version(3.4)
                    self.dev.set_socketPersistent(True)
                    self.dev.set_socketTimeout(0.5)
                    st_init = self.dev.status()
                    if isinstance(st_init, dict) and 'dps' in st_init:
                        with self.lock:
                            for k, v in st_init['dps'].items():
                                self.states[int(k) if k.isdigit() else k] = v
                        self.mode = "Local"
                        return True
                except Exception:
                    pass
            return False

        def _fetch_cloud_status(self):
            try:
                res = cloud_client.getstatus(self.dev_id)
                if isinstance(res, dict) and 'result' in res:
                    with self.lock:
                        if time.time() < self.lock_until:
                            return True
                        for item in res['result']:
                            code = item.get('code')
                            val = item.get('value')
                            if code.startswith('switch_'):
                                sw_idx = int(code.replace('switch_', ''))
                                self.states[sw_idx] = val
                            elif code == 'switch':
                                self.states[1] = val
                            elif code == 'cur_voltage':
                                self.states[20] = val
                            elif code == 'cur_current':
                                self.states[18] = val
                            elif code == 'cur_power':
                                self.states[19] = val
                            elif code == 'add_ele':
                                self.states[17] = val
                            elif code == 'switch_led':
                                self.states[20] = val
                            elif code == 'bright_value_v2':
                                self.states[22] = val
                    self.mode = "Cloud"
                    return True
            except Exception:
                pass
            return False

        def _worker_loop(self):
            if not self._init_local():
                self._fetch_cloud_status()

            while self.running:
                if self.mode == "Local" and self.dev:
                    try:
                        with self.lock:
                            data = self.dev.receive()
                        if isinstance(data, dict) and 'dps' in data:
                            with self.lock:
                                if time.time() >= self.lock_until:
                                    for k, v in data['dps'].items():
                                        self.states[int(k) if k.isdigit() else k] = v
                    except Exception:
                        self.mode = "Cloud"
                        self._fetch_cloud_status()
                else:
                    self._fetch_cloud_status()
                    time.sleep(1.5)

        def send_command(self, switch_no, state):
            # 1. ล็อกสถานะไว้ 1.5 วินาที ป้องกันไม่ให้ Loop ดึงค่าเก่ามาเขียนทับ
            with self.lock:
                self.states[switch_no] = state
                self.lock_until = time.time() + 1.5

            # 2. ส่งคำสั่ง
            if self.mode == "Local" and self.dev:
                try:
                    res = self.dev.set_status(state, switch=switch_no)
                    if isinstance(res, dict) and 'Error' not in res:
                        return
                except Exception:
                    self.mode = "Cloud"

            # 3. Fallback Cloud Command (ส่งทั้งแบบ standard code และ switch_x)
            try:
                code_name = f"switch_{switch_no}" if self.dev_cat in ['kg', 'tdq'] and switch_no > 1 else "switch_1"
                if self.dev_cat == 'dlq' or self.dev_cat == 'tdq':
                    code_name = "switch_1" if switch_no == 1 else f"switch_{switch_no}"
                
                commands = {'commands': [{'code': code_name, 'value': bool(state)}]}
                res = cloud_client.sendcommand(self.dev_id, commands)
                if not res.get('success', False):
                    # ลองส่ง code "switch" แบบธรรมดาเผื่อรุ่นทั่วไป
                    cloud_client.sendcommand(self.dev_id, {'commands': [{'code': 'switch', 'value': bool(state)}]})
            except Exception:
                pass

        def set_custom_dp(self, dp_id, code_name, value):
            with self.lock:
                self.states[dp_id] = value
                self.lock_until = time.time() + 1.5
                
            if self.mode == "Local" and self.dev:
                try:
                    self.dev.set_value(dp_id, value)
                    return
                except Exception:
                    self.mode = "Cloud"

            try:
                cloud_client.sendcommand(self.dev_id, {'commands': [{'code': code_name, 'value': value}]})
            except Exception:
                pass

        def get_data(self):
            with self.lock:
                return self.states.copy(), self.mode

    return HybridManager(dev_id, dev_key, dev_cat)

active_worker = get_hybrid_manager(DEV_ID, DEV_KEY, DEV_CATEGORY)

# ==========================================
# 6. UI Control Panel (แก้ปุ่มเด้งกลับถาวร)
# ==========================================
st.title(f"⚡ {DEV_NAME}")

# --- 1. สวิตช์ 4 ช่อง (4Gang Switch) ---
if DEV_CATEGORY == 'kg' and '4Gang' in DEV_PRODUCT:
    st.subheader("💡 แผงควบคุมสวิตช์ 4 ช่อง")
    
    @st.fragment(run_every="0.8s")
    def render_4gang():
        st_dict, mode = active_worker.get_data()
        mode_badge = "🟢 ในวงแลน (Local Fast)" if mode == "Local" else "☁️ ระยะไกล (Cloud Mode)"
        st.caption(f"โหมดการเชื่อมต่อ: **{mode_badge}**")
            
        col1, col2 = st.columns(2)
        for i in range(1, 5):
            target_col = col1 if i in [1, 3] else col2
            with target_col:
                with st.container():
                    is_on = bool(st_dict.get(i, False))
                    badge = "🟢 กำลังเปิด" if is_on else "⚪ ปิดอยู่"
                    st.markdown(f"#### ปุ่มที่ {i}")
                    st.write(f"สถานะ: **{badge}**")
                    
                    b_on, b_off = st.columns(2)
                    with b_on:
                        if st.button("เปิด (ON)", key=f"btn_on_{DEV_ID}_{i}", use_container_width=True):
                            active_worker.send_command(i, True)
                    with b_off:
                        if st.button("ปิด (OFF)", key=f"btn_off_{DEV_ID}_{i}", use_container_width=True):
                            active_worker.send_command(i, False)
                    st.write("")

    render_4gang()

# --- 2. Smart Breaker / Meter วัดพลังงาน ---
elif DEV_CATEGORY == 'dlq':
    st.subheader("⚡ ระบบควบคุมและตรวจวัดพลังงานไฟฟ้า")
    
    @st.fragment(run_every="0.8s")
    def render_meter():
        st_dict, mode = active_worker.get_data()
        mode_badge = "🟢 ในวงแลน (Local Fast)" if mode == "Local" else "☁️ ระยะไกล (Cloud Mode)"
        st.caption(f"โหมดการเชื่อมต่อ: **{mode_badge}**")
            
        main_switch = bool(st_dict.get(1, False))
        switch_badge = "🟢 ต่อวงจร (ON)" if main_switch else "🔴 ตัดวงจร (OFF)"
        
        with st.container():
            st.markdown(f"### สถานะเมนเบรคเกอร์: {switch_badge}")
            b1, b2 = st.columns(2)
            with b1:
                if st.button("🟢 สั่งจ่ายไฟ (ON)", key=f"brk_on_{DEV_ID}", use_container_width=True):
                    active_worker.send_command(1, True)
            with b2:
                if st.button("🔴 สั่งตัดไฟ (OFF)", key=f"brk_off_{DEV_ID}", use_container_width=True):
                    active_worker.send_command(1, False)
        
        st.write("")
        st.subheader("📊 ค่าทางไฟฟ้า Real-time")
        v = float(st_dict.get(20, 0)) / 10.0
        a = float(st_dict.get(18, 0)) / 1000.0
        w = float(st_dict.get(19, 0)) / 10.0
        kwh = float(st_dict.get(17, 0)) / 100.0

        m1, m2, m3, m4 = st.columns(4)
        m1.metric("แรงดันไฟ (V)", f"{v:.1f} V")
        m2.metric("กระแสไฟ (A)", f"{a:.3f} A")
        m3.metric("กำลังไฟฟ้า (W)", f"{w:.1f} W")
        m4.metric("พลังงานสะสม (kWh)", f"{kwh:.2f} kWh")

    render_meter()

# --- 3. หลอดไฟอัจฉริยะ (Smart Bulb) ---
elif DEV_CATEGORY == 'dj':
    st.subheader("💡 ควบคุมหลอดไฟอัจฉริยะ")
    
    @st.fragment(run_every="0.8s")
    def render_bulb():
        st_dict, mode = active_worker.get_data()
        mode_badge = "🟢 ในวงแลน (Local Fast)" if mode == "Local" else "☁️ ระยะไกล (Cloud Mode)"
        st.caption(f"โหมดการเชื่อมต่อ: **{mode_badge}**")
            
        bulb_on = bool(st_dict.get(20, False))
        bright_val = int(st_dict.get(22, 500))
        
        with st.container():
            st.markdown(f"สถานะ: **{'🟢 เปิดอยู่' if bulb_on else '⚪ ปิดอยู่'}**")
            b1, b2 = st.columns(2)
            with b1:
                if st.button("🟢 เปิดไฟ", key=f"bulb_on_{DEV_ID}", use_container_width=True):
                    active_worker.set_custom_dp(20, 'switch_led', True)
            with b2:
                if st.button("🔴 ปิดไฟ", key=f"bulb_off_{DEV_ID}", use_container_width=True):
                    active_worker.set_custom_dp(20, 'switch_led', False)
            
            st.write("ระดับความสว่าง:")
            new_bright = st.slider("Brightness", 10, 1000, bright_val, key=f"sld_{DEV_ID}", label_visibility="collapsed")
            if st.button("บันทึกความสว่าง", key=f"save_b_{DEV_ID}"):
                active_worker.set_custom_dp(22, 'bright_value_v2', new_bright)

    render_bulb()

# --- 4. สวิตช์/เบรคเกอร์เดี่ยวทั่วไป (WiFi Breaker L) ---
else:
    st.subheader("🔌 สวิตช์ควบคุม 1 ช่อง")
    
    @st.fragment(run_every="0.8s")
    def render_single():
        st_dict, mode = active_worker.get_data()
        mode_badge = "🟢 ในวงแลน (Local Fast)" if mode == "Local" else "☁️ ระยะไกล (Cloud Mode)"
        st.caption(f"โหมดการเชื่อมต่อ: **{mode_badge}**")
            
        is_on = bool(st_dict.get(1, False))
        badge = "🟢 กำลังเปิด" if is_on else "⚪ ปิดอยู่"
        
        with st.container():
            st.markdown(f"สถานะ: **{badge}**")
            b1, b2 = st.columns(2)
            with b1:
                if st.button("🟢 เปิด (ON)", key=f"single_on_{DEV_ID}", use_container_width=True):
                    active_worker.send_command(1, True)
            with b2:
                if st.button("🔴 ปิด (OFF)", key=f"single_off_{DEV_ID}", use_container_width=True):
                    active_worker.send_command(1, False)

    render_single()
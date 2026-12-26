use anyhow::{anyhow, Result};

/// 统一端口实现来自 `family-core`；本文件只保留 Tauri 层的错误类型转换。
pub fn find_free_port() -> Result<u16> {
    family_core::port::find_free_port().map_err(|error| anyhow!("无法找到空闲端口：{error}"))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_find_free_port() {
        let port = find_free_port().unwrap();
        assert!(port > 0);
        assert!(port < 65535);
        assert!(family_core::port::is_port_free(port));
    }
}

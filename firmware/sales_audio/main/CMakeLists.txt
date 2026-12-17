idf_component_register(SRCS "probe.c" "upload.c" "remind.c" "probe_logic.c" "retry_logic.c"
                       "transfer_timing.c" "ring_buffer.c" "frame_assembler.c"
                       "session_rotation.c" "feature_flags.c" "font_cn_14.c" "font_cn_20.c"
    REQUIRES bsp esp_driver_usb_serial_jtag esp_event esp_http_client esp_hw_support
             esp_netif esp_timer esp_wifi json lwip nvs_flash)

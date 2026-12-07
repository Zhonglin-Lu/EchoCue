idf_component_register(SRCS "probe.c" "upload.c"
    REQUIRES bsp esp_driver_usb_serial_jtag esp_event esp_http_client esp_hw_support
             esp_netif esp_timer esp_wifi lwip nvs_flash)

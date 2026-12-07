set(bsp_external esp_lvgl_port button esp_codec_dev)
if("$ENV{PASSPORT_AUDIO_CACHED_COMPONENTS}" STREQUAL "1")
    # The audio probe registers the production cache as local components.
    set(bsp_external espressif__esp_lvgl_port espressif__button espressif__esp_codec_dev)
endif()

idf_component_register(
    SRCS "src/bsp_i2c.c"
         "src/bsp_display.c"
         "src/bsp_display_lvgl.c"
         "src/bsp_display_rounding.c"
         "src/bsp_button.c"
         "src/bsp_audio.c"
         "src/bsp_es8311_sleep_check.c"
         "src/bsp_battery.c"
    INCLUDE_DIRS "include"
    REQUIRES driver esp_driver_i2c esp_driver_i2s esp_lcd esp_adc ${bsp_external}
    PRIV_REQUIRES esp_timer
)

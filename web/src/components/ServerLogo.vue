<script setup lang="ts">
import { computed } from 'vue'
import { mediaServerType } from '@/lib/server'

/** Emby 与 Jellyfin 的图标，与播放器中看到的一致；旁边必须同时写出名称。 */
const props = withDefaults(defineProps<{ type: string; size?: number }>(), { size: 34 })
const type = computed(() => mediaServerType(props.type))

// 图形取自 Simple Icons，改为白色并加了底色，只能用来标明服务器类型，不适用本项目的 MIT 许可证：
// Jellyfin 图标 © Jellyfin 贡献者，CC BY-SA 4.0；Emby 图标归 Emby 所有。详见 docs/dev/notices.md
const SHAPES = {
  emby: 'M11.041 0c-.007 0-1.456 1.43-3.219 3.176L4.615 6.352l.512.513.512.512-2.819 2.791L0 12.961l1.83 1.848c1.006 1.016 2.438 2.46 3.182 3.209l1.351 1.359.508-.496c.28-.273.515-.498.524-.498.008 0 1.266 1.264 2.794 2.808L12.97 24l.187-.182c.23-.225 5.007-4.95 5.717-5.656l.52-.516-.502-.513c-.276-.282-.5-.52-.496-.53.003-.009 1.264-1.26 2.802-2.783 1.538-1.522 2.8-2.776 2.803-2.785.005-.012-3.617-3.684-6.107-6.193L17.65 4.6l-.505.505c-.279.278-.517.501-.53.497-.013-.005-1.27-1.267-2.793-2.805A449.655 449.655 0 0011.041 0zM9.223 7.367c.091.038 7.951 4.608 7.957 4.627.003.013-1.781 1.056-3.965 2.32a999.898 999.898 0 01-3.996 2.307c-.019.006-.026-1.266-.026-4.629 0-3.7.007-4.634.03-4.625Z',
  jellyfin:
    'M12 .002C8.826.002-1.398 18.537.16 21.666c1.56 3.129 22.14 3.094 23.682 0C25.384 18.573 15.177 0 12 0zm7.76 18.949c-1.008 2.028-14.493 2.05-15.514 0C3.224 16.9 9.92 4.755 12.003 4.755c2.081 0 8.77 12.166 7.759 14.196zM12 9.198c-1.054 0-4.446 6.15-3.93 7.189.518 1.04 7.348 1.027 7.86 0 .511-1.027-2.874-7.19-3.93-7.19z',
}
</script>

<template>
  <span
    v-if="type"
    class="logo"
    :class="`logo--${type}`"
    :style="{ width: `${size}px`, height: `${size}px` }"
    aria-hidden="true"
  >
    <svg viewBox="0 0 24 24"><path :d="SHAPES[type]" fill="currentColor" /></svg>
  </span>
</template>

<style scoped>
.logo {
  display: inline-grid;
  flex: none;
  place-items: center;
  border-radius: 26%;
  color: #fff;
}

.logo svg {
  width: 62%;
  height: 62%;
}

.logo--emby {
  background: #3f9a39;
}

.logo--jellyfin {
  background: linear-gradient(135deg, #aa5cc3, #0088c0);
}
</style>

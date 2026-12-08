<template>
  <div class="product-identity">
    <ElImage
      v-if="imageUrl"
      class="product-picture"
      :src="imageUrl"
      :preview-src-list="[imageUrl]"
      preview-teleported
      fit="contain"
      :alt="title || asin"
      referrerpolicy="no-referrer"
    >
      <template #error><span class="picture-fallback">图片暂不可用</span></template>
    </ElImage>
    <span v-else class="product-picture picture-fallback">暂无图片</span>
    <div class="product-description">
      <div class="product-title" :title="title || '等待首次采集'">
        {{ title || "等待首次采集" }}
      </div>
      <ElLink
        :href="`https://www.amazon.com/dp/${asin}`"
        target="_blank"
        rel="noopener noreferrer"
        type="primary"
      >
        {{ asin }}
      </ElLink>
    </div>
  </div>
</template>

<script setup lang="ts">
defineProps<{ asin: string; title?: string | null; imageUrl?: string | null }>();
</script>

<style scoped>
.product-identity {
  display: flex;
  gap: 12px;
  align-items: center;
  padding: 8px 0;
}

.product-picture {
  flex-shrink: 0;
  width: 76px;
  height: 76px;
  background: #fff;
  border: 1px solid var(--el-border-color-light);
  border-radius: 6px;
}

.picture-fallback {
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 12px;
  color: var(--el-text-color-secondary);
  text-align: center;
}

.product-picture .picture-fallback {
  height: 100%;
}

.product-description {
  min-width: 0;
}

.product-title {
  display: -webkit-box;
  margin-bottom: 6px;
  overflow: hidden;
  -webkit-line-clamp: 3;
  line-height: 1.5;
  overflow-wrap: anywhere;
  -webkit-box-orient: vertical;
}
</style>

<template>
  <label>
    供电方式
    <ElSelect
      v-model="power"
      aria-label="供电方式"
      placeholder="不带电"
      filterable
      allow-create
      clearable
      style="width: 220px"
    >
      <ElOption label="不带电" value="无电源" />
      <ElOption label="电池供电" value="电池供电" />
    </ElSelect>
    <ElText type="info">其他供电方式可输入店小秘选项原文后按回车</ElText>
  </label>
</template>

<script setup lang="ts">
const power = defineModel<string>();
</script>

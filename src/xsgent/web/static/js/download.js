// 下载工作区里的文件或目录：目录面板、对话里提到的文件、读写文件的工具行共用。
// 先问服务端能不能下（不存在、超出工作区、目录太大都在这里报原因），再交给浏览器保存；目录由服务端边打包边发。
import { api } from "./api.js";
import { formatSize, h, toast } from "./util.js";

export async function downloadPath(session, path) {
  let info;
  try {
    info = await api.call("files.inspect", { session, path });
  } catch (error) {
    return toast(`无法下载：${error.message}`, "error");
  }
  const link = h("a", { href: `/api/download?${new URLSearchParams({ session, path })}`, download: info.name, hidden: true });
  document.body.append(link);
  link.click();
  link.remove();
  toast(info.folder ? `正在打包下载 ${info.name}（${info.files} 个文件，共 ${formatSize(info.size)}）` : `开始下载 ${info.name}（${formatSize(info.size)}）`);
}

/** 下载按钮上的说明文字。 */
export const downloadTitle = (info) => (info.folder ? `打包下载目录 ${info.path}（zip）` : `下载 ${info.path}（${formatSize(info.size)}）`);

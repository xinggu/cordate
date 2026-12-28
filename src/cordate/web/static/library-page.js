'use strict';
const translateLibraryPage=globalThis.CordateI18n.t;

async function openLibrary(){
  hideNotice();
  try{
    if(!token&&!browserSession&&!triedLocalSession)await connectLocalBrowser();
    await agentStudio.open();
    $('library-login').hidden=true;
  }catch(error){
    if(error.status!==401){notice(translateLibraryPage(error.message),true);return;}
    token='';sessionStorage.removeItem('cordate-token');
    browserSession='';$('agent-studio').hidden=true;$('library-login').hidden=false;
    $('library-help').textContent=error.details?.credential_path?translateLibraryPage('凭证文件位于 {path}',{path:error.details.credential_path}):translateLibraryPage('请输入此工作台的操作员凭证。');
  }
}
$('library-login').onsubmit=async event=>{
  event.preventDefault();
  token=$('library-token').value.trim();$('library-token').value='';
  await openLibrary();
  if(token&&$('library-login').hidden)sessionStorage.setItem('cordate-token',token);
};
window.addEventListener('hashchange',openLibrary);
openLibrary();

package main

import (
 "context"
 "encoding/json"
 "errors"
 "flag"
 "fmt"
 "io"
 "net"
 "net/http"
 "net/http/httptrace"
 "net/url"
 "os"
 "os/signal"
 "sort"
 "sync"
 "sync/atomic"
 "syscall"
 "time"
)

type stream struct {
 Endpoint string `json:"endpoint,omitempty"`
 StatsEvents int `json:"stats_events,omitempty"`
 Bytes int64 `json:"bytes"`
 HTTP int `json:"http_status"`
 Requests int `json:"completed_requests"`
 RemoteIPs []string `json:"remote_ips"`
 Error string `json:"error,omitempty"`
}
type result struct {
 Accounting string `json:"accounting,omitempty"`
 Provider string `json:"provider"`
 Direction string `json:"direction"`
 Endpoint string `json:"endpoint"`
 Status string `json:"status"`
 StartedAt time.Time `json:"started_at"`
 Duration float64 `json:"duration_seconds"`
 Bytes int64 `json:"bytes"`
 Mbps float64 `json:"mbps"`
 Streams []stream `json:"streams,omitempty"`
 Error string `json:"error,omitempty"`
 Retransmits *int64 `json:"tcp_retransmits,omitempty"`
}

func newHTTPClient(n int) *http.Client {
 return pinnedHTTPClient(n, nil, "", 5*time.Second)
}

func pinnedHTTPClient(n int, pins map[string]string, bind string, timeout time.Duration) *http.Client {
 return &http.Client{
  Transport: &http.Transport{
   DialContext: func(ctx context.Context, _, addr string) (net.Conn,error) {
    d := net.Dialer{Timeout: timeout}
    if bind!="" {d.LocalAddr=&net.TCPAddr{IP:net.ParseIP(bind)}}
    if pins!=nil {
     host,port,err:=net.SplitHostPort(addr)
     if err!=nil {return nil,err}
     ip,ok:=pins[host]
     if !ok {return nil,errors.New("destination not in approved measurement plan")}
     addr=net.JoinHostPort(ip,port)
    }
    return d.DialContext(ctx,"tcp4",addr)
   },
   TLSHandshakeTimeout: 5*time.Second,
   ResponseHeaderTimeout: 10*time.Second,
   DisableCompression: true,
   MaxConnsPerHost: n,
   MaxIdleConnsPerHost: n,
   IdleConnTimeout: 15*time.Second,
  },
  CheckRedirect: func(*http.Request, []*http.Request) error {return http.ErrUseLastResponse},
 }
}

// Only a complete successful HTTP exchange contributes upload bytes.
type uploadBody struct {
 size int64
 read atomic.Int64
}
func (b *uploadBody) Read(p []byte) (int,error) {
 left := b.size-b.read.Load()
 if left<=0 {return 0,io.EOF}
 if int64(len(p))>left {p=p[:int(left)]}
 clear(p)
 b.read.Add(int64(len(p)))
 return len(p),nil
}

func request(ctx context.Context, client *http.Client, target, direction string, size int64, s *stream, ips *sync.Map) error {
 trace:= &httptrace.ClientTrace{GotConn:func(info httptrace.GotConnInfo){
  host,_,err:=net.SplitHostPort(info.Conn.RemoteAddr().String())
  if err==nil {ips.Store(host,true)}
 }}
 ctx=httptrace.WithClientTrace(ctx,trace)
 method:=http.MethodGet
 var body io.Reader
 var upload *uploadBody
 if direction=="upload" {
  method=http.MethodPost
  upload=&uploadBody{size:size}
  body=upload
 }
 req,err:=http.NewRequestWithContext(ctx,method,target,body)
 if err!=nil {return err}
 req.Header.Set("Accept-Encoding","identity")
 req.Header.Set("Cache-Control","no-cache")
 if upload!=nil {
  req.ContentLength=size
  req.Header.Set("Content-Type","application/octet-stream")
 }
 resp,err:=client.Do(req)
 if err!=nil {return err}
 defer resp.Body.Close()
 s.HTTP=resp.StatusCode
 if resp.StatusCode<200 || resp.StatusCode>=300 || (upload==nil && resp.StatusCode!=http.StatusOK) {
  return fmt.Errorf("HTTP %d",resp.StatusCode)
 }
 if upload==nil {
  n,err:=io.Copy(io.Discard,resp.Body)
  s.Bytes+=n
  if err!=nil {return err}
  if n==0 {return errors.New("empty download response")}
 } else {
  _,err=io.Copy(io.Discard,io.LimitReader(resp.Body,1<<20))
  if err!=nil {return err}
  if upload.read.Load()!=size {return errors.New("incomplete upload body")}
  s.Bytes+=size
 }
 s.Requests++
 return nil
}

func measureHTTP(parent context.Context, client *http.Client, provider, target, direction string, size int64, n int, duration time.Duration) result {
 start:=time.Now()
 ctx,cancel:=context.WithTimeout(parent,duration)
 defer cancel()
 u,_:=url.Parse(target)
 out:=result{Provider:provider,Direction:direction,Endpoint:u.Host,Status:"ok",StartedAt:start.UTC(),Streams:make([]stream,n)}
 var wg sync.WaitGroup
 for i:=range out.Streams {
  wg.Add(1)
  go func(i int){
   defer wg.Done()
   s:=&out.Streams[i]
   var ips sync.Map
   for ctx.Err()==nil {
    err:=request(ctx,client,target,direction,size,s,&ips)
    if err!=nil {
     // A partial download at the planned cutoff is valid.
     // A partial upload is never credited.
     if !(parent.Err()==nil && errors.Is(ctx.Err(),context.DeadlineExceeded) && (errors.Is(err,context.DeadlineExceeded)||errors.Is(err,context.Canceled))) {
      s.Error=err.Error()
     }
     break
    }
   }
   ips.Range(func(ip,_ any) bool {s.RemoteIPs=append(s.RemoteIPs,ip.(string));return true})
   sort.Strings(s.RemoteIPs)
   if s.Bytes==0 && s.Error=="" {s.Error="no measured bytes"}
  }(i)
 }
 wg.Wait()
 out.Duration=time.Since(start).Seconds()
 for _,s:=range out.Streams {
  out.Bytes+=s.Bytes
  if s.Error!="" {out.Status="measurement_failed"}
 }
 if parent.Err()!=nil {out.Status="measurement_failed";out.Error=parent.Err().Error()}
 out.Mbps=float64(out.Bytes)*8/out.Duration/1e6
 return out
}

func run(ctx context.Context, args []string) int {
 fs:=flag.NewFlagSet("stolas-probe",flag.ContinueOnError)
 provider:=fs.String("provider","selectel","selectel, yandex or iperf3")
 direction:=fs.String("direction","download","download or upload")
 target:=fs.String("url","","Selectel HTTPS download URL")
 host:=fs.String("host","","iperf3 server")
 port:=fs.Int("port",5201,"iperf3 server port")
 n:=fs.Int("streams",4,"parallel connections")
 duration:=fs.Duration("duration",15*time.Second,"measurement duration")
 prepare:=fs.Bool("prepare",false,"resolve/discover without transferring measurement data")
 execute:=fs.Bool("execute-plan",false,"execute the approved JSON plan on stdin")
 bind:=fs.String("bind","","local IPv4 address")
 connectTimeout:=fs.Duration("connect-timeout",5*time.Second,"connection timeout")
 if fs.Parse(args)!=nil || fs.NArg()!=0 {return 2}
 if *n<1 || *n>16 || *duration<time.Second || *duration>2*time.Minute || (*direction!="download" && *direction!="upload") {
  fmt.Fprintln(os.Stderr,"invalid streams, duration or direction")
  return 2
 }
 if (*prepare && *execute) || (*bind!="" && (net.ParseIP(*bind)==nil || net.ParseIP(*bind).To4()==nil)) ||
  *connectTimeout<time.Second || *connectTimeout>30*time.Second {
  fmt.Fprintln(os.Stderr,"invalid plan or network options")
  return 2
 }
 if *prepare || *execute {
  return runPlan(ctx,*prepare,*provider,*direction,*target,*host,*port,*n,*duration,*bind,*connectTimeout)
 }
 var out result
 switch *provider {
 case "selectel","yandex":
  client:=pinnedHTTPClient(*n,nil,*bind,*connectTimeout)
  defer client.CloseIdleConnections()
  if *provider=="selectel" {
   if *direction!="download" {fmt.Fprintln(os.Stderr,"Selectel upload is not supported");return 2}
   if *target=="" {*target="https://speedtest.selectel.ru/1GB"}
  } else {
   if *target!="" {fmt.Fprintln(os.Stderr,"Yandex endpoint must be discovered");return 2}
   discovery,cancel:=context.WithTimeout(ctx,10*time.Second)
   d,err:=discoverYandex(discovery,client)
   cancel()
   if err==nil && *direction=="upload" {
    out=measureYandexUploadWithClients(ctx,selectYandexUploads(d,*n),*duration,nil,*bind,*connectTimeout)
    break
   }
   if err==nil {*target,err=selectYandexDownload(d)}
   if err!=nil {
    out=result{Provider:*provider,Direction:*direction,Status:"measurement_failed",StartedAt:time.Now().UTC(),Error:err.Error()}
    break
   }
  }
  if !validHTTPS(*target) {fmt.Fprintln(os.Stderr,"invalid HTTPS endpoint");return 2}
  out=measureHTTP(ctx,client,*provider,*target,*direction,0,*n,*duration)
 case "iperf3":
  if *host=="" || *port<1 || *port>65535 || *duration%time.Second!=0 {fmt.Fprintln(os.Stderr,"invalid iperf3 host, port or duration");return 2}
  out=measureIperfBound(ctx,*host,*port,*direction,*n,*duration,*bind,*connectTimeout)
 default:
  fmt.Fprintln(os.Stderr,"unknown provider")
  return 2
 }
 if err:=json.NewEncoder(os.Stdout).Encode(out);err!=nil {fmt.Fprintln(os.Stderr,err);return 1}
 if out.Status!="ok" {return 1}
 return 0
}

func main(){
 ctx,cancel:=signal.NotifyContext(context.Background(),os.Interrupt,syscall.SIGTERM)
 defer cancel()
 os.Exit(run(ctx,os.Args[1:]))
}

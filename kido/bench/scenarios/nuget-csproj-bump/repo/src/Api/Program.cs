using Newtonsoft.Json;

var app = WebApplication.CreateBuilder(args).Build();
app.MapGet("/echo", (string body) => JsonConvert.DeserializeObject(body));
app.Run();
